#!/usr/bin/env python3
"""Run inside the existing Mininet CLI with its net object.

Purpose: compare CUBIC and BBR using repeated TCP tests and competition.
Traffic stays between h1 and h2. Only s1-eth2 is shaped.
Outputs go into a new timestamped folder, preserving earlier evidence.
"""

import csv
import json
import re
import statistics
import subprocess
import time
from datetime import datetime
from pathlib import Path

h1, h2 = net.get("h1"), net.get("h2")
OUT = Path.cwd() / datetime.now().strftime("exp5_results_%Y%m%d_%H%M%S")
OUT.mkdir(exist_ok=False)
LOSSES = [0, 0.1, 0.5, 1, 2]
ALGORITHMS = ["cubic", "bbr"]


def save(name, text):
    (OUT / name).write_text(text)


def root_command(args):
    result = subprocess.run(
        args, text=True, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, check=True
    )
    return result.stdout


def queue_stats():
    return root_command(
        ["tc", "-s", "qdisc", "show", "dev", "s1-eth2"]
    )


def configure(loss, limit):
    # replace changes settings; do not assume it resets cumulative counters.
    root_command([
        "tc", "qdisc", "replace", "dev", "s1-eth2", "root", "netem",
        "delay", "100ms", "loss", f"{loss}%",
        "rate", "20mbit", "limit", str(limit)
    ])
    time.sleep(1)


def select_cc(cc):
    # Change the default inside the sending host, not the WSL namespace.
    result = h1.cmd(
        f"sysctl -w net.ipv4.tcp_congestion_control={cc}"
    ).strip()
    actual = h1.cmd(
        "sysctl -n net.ipv4.tcp_congestion_control"
    ).strip()
    print(result, flush=True)
    if actual != cc:
        raise RuntimeError(f"Could not select {cc}: {actual}")


def start_client(label, cc, port, duration):
    # -C also makes the per-connection selection explicit.
    command = [
        "/usr/bin/iperf3", "-c", "10.0.0.2", "-p", str(port),
        "-C", cc, "-t", str(duration), "-J"
    ]
    save(label + "_command.txt", "h1 " + " ".join(command) + "\n")
    output = (OUT / (label + ".json")).open("w")
    errors = (OUT / (label + ".err")).open("w")
    try:
        process = h1.popen(command, stdout=output, stderr=errors)
    finally:
        output.close()
        errors.close()
    return process


def finish(process, label):
    try:
        code = process.wait(timeout=90)
    except subprocess.TimeoutExpired:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        raise RuntimeError(f"{label}: client timed out")
    if code:
        raise RuntimeError(f"{label}: client exit code {code}")


def parse_result(label, expected_cc, duration):
    data = json.loads((OUT / (label + ".json")).read_text())
    if data.get("error"):
        raise RuntimeError(f"{label}: {data['error']}")
    end = data["end"]
    if end.get("sender_tcp_congestion") != expected_cc:
        raise RuntimeError(f"{label}: unexpected sender algorithm")
    if end["sum_sent"]["seconds"] < duration - 1:
        raise RuntimeError(f"{label}: incomplete test")

    save(label + "_end.txt", json.dumps(end, indent=2) + "\n")
    return {
        "sender_Mbps": end["sum_sent"]["bits_per_second"] / 1e6,
        "receiver_Mbps": end["sum_received"]["bits_per_second"] / 1e6,
        "retransmits": end["sum_sent"]["retransmits"],
    }


def capture_socket(label, port):
    # Save the whole output. Select the socket with the most bytes sent,
    # avoiding iperf3's small control connection when extracting RTT.
    text = h1.cmd(f"ss -tin dst 10.0.0.2 dport = :{port}")
    save(label + "_ss.txt", text)
    candidates = []
    for line in text.splitlines():
        sent = re.search(r"\bbytes_sent:(\d+)", line)
        rtt = re.search(r"\brtt:([\d.]+)/", line)
        if sent and rtt:
            candidates.append((int(sent.group(1)), float(rtt.group(1))))
    return max(candidates)[1] if candidates else None


def write_csv(name, rows):
    with (OUT / name).open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def main():
    available = h1.cmd(
        "sysctl -n net.ipv4.tcp_available_congestion_control"
    ).split()
    if not all(cc in available for cc in ALGORITHMS):
        raise RuntimeError(f"Required algorithms unavailable: {available}")

    for port in [5201, 5202]:
        if "LISTEN" not in h2.cmd(f"ss -ltn sport = :{port}"):
            raise RuntimeError(f"h2 server missing on port {port}")

    save("environment.txt",
         datetime.now().astimezone().isoformat() + "\n"
         + root_command(["uname", "-r"])
         + root_command(["iperf3", "--version"])
         + "Available CC: " + " ".join(available) + "\n")

    rows = []
    for loss in LOSSES:
        for cc in ALGORITHMS:
            for trial in range(1, 4):
                label = f"{cc}_loss{loss}_r{trial}"
                print(f"\nRUN {label}", flush=True)
                configure(loss, 1000)
                select_cc(cc)
                save(label + "_tc_before.txt", queue_stats())

                process = start_client(label, cc, 5201, 30)
                time.sleep(10)
                rtt = capture_socket(label, 5201)
                finish(process, label)
                time.sleep(2)

                save(label + "_tc_after.txt", queue_stats())
                values = parse_result(label, cc, 30)
                row = dict(
                    algorithm=cc, loss_percent=loss, trial=trial,
                    **values, sampled_RTT_ms=rtt
                )
                rows.append(row)
                write_csv("individual_runs.csv", rows)
                print(
                    f"Send={values['sender_Mbps']:.3f} Mbps "
                    f"Recv={values['receiver_Mbps']:.3f} Mbps "
                    f"Retr={values['retransmits']} RTTsample={rtt}",
                    flush=True
                )

    # Sample standard deviation describes spread across the three runs.
    summary = []
    for loss in LOSSES:
        for cc in ALGORITHMS:
            group = [r for r in rows
                     if r["algorithm"] == cc and r["loss_percent"] == loss]
            rtts = [r["sampled_RTT_ms"] for r in group
                    if r["sampled_RTT_ms"] is not None]
            summary.append({
                "algorithm": cc,
                "loss_percent": loss,
                "sender_mean_Mbps": statistics.mean(
                    r["sender_Mbps"] for r in group),
                "sender_SD_Mbps": statistics.stdev(
                    r["sender_Mbps"] for r in group),
                "receiver_mean_Mbps": statistics.mean(
                    r["receiver_Mbps"] for r in group),
                "receiver_SD_Mbps": statistics.stdev(
                    r["receiver_Mbps"] for r in group),
                "mean_retransmits": statistics.mean(
                    r["retransmits"] for r in group),
                "mean_sampled_RTT_ms": statistics.mean(rtts) if rtts else None,
                "RTT_samples": len(rtts),
            })
    write_csv("matrix_summary.csv", summary)

    print("\nMATRIX SUMMARY: three runs per setting; SD = sample SD")
    print("CC Loss% SendMean SendSD RecvMean RecvSD RetrMean RTTsample_ms")
    for r in summary:
        print(
            f"{r['algorithm']} {r['loss_percent']} "
            f"{r['sender_mean_Mbps']:.3f} {r['sender_SD_Mbps']:.3f} "
            f"{r['receiver_mean_Mbps']:.3f} {r['receiver_SD_Mbps']:.3f} "
            f"{r['mean_retransmits']:.2f} {r['mean_sampled_RTT_ms']}",
            flush=True
        )

    competition = []
    for limit in [1000, 250]:
        label = f"competition_limit{limit}"
        configure(0, limit)
        save(label + "_tc_before.txt", queue_stats())

        # Independent servers allow both clients to run concurrently.
        cubic = start_client(label + "_cubic", "cubic", 5201, 60)
        bbr = start_client(label + "_bbr", "bbr", 5202, 60)
        time.sleep(10)
        capture_socket(label + "_cubic", 5201)
        capture_socket(label + "_bbr", 5202)
        finish(cubic, label + "_cubic")
        finish(bbr, label + "_bbr")
        time.sleep(2)
        save(label + "_tc_after.txt", queue_stats())

        c = parse_result(label + "_cubic", "cubic", 60)
        b = parse_result(label + "_bbr", "bbr", 60)
        x, y = c["receiver_Mbps"], b["receiver_Mbps"]
        # Jain's index uses receiver rates consistently for both flows.
        fairness = (x + y) ** 2 / (2 * (x*x + y*y)) if x*x + y*y else None
        competition.append({
            "queue_limit": limit,
            "cubic_receiver_Mbps": x,
            "bbr_receiver_Mbps": y,
            "Jain_index": fairness,
        })
        write_csv("competition_summary.csv", competition)
        print(
            f"\nCOMPETITION limit={limit}: "
            f"CUBIC={x:.3f} BBR={y:.3f} Mbps Jain={fairness}",
            flush=True
        )

    print(f"\nCOMPLETE. Saved output: {OUT}", flush=True)


# Testing: compare summaries with saved JSON end sections and inspect ss/tc.
# Limits: RTT is a 10-second snapshot, not a whole-run RTT average.
# Random loss and finite test duration can cause run-to-run variation.
# Fallback: stop on an invalid run; retain its files and investigate.
# The lecture-formula plot is deferred until the formula is confirmed.
try:
    main()
except Exception as error:
    print(f"\nSTOPPED: {error}\nEvidence retained in {OUT}", flush=True)
    raise
