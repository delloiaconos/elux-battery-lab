"""Battery-test execution engine, independent from CLI and file parsing."""

from __future__ import annotations

import csv
import json
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Sequence

from battery_cycler.instruments.keithley2461 import ScpiClient, configure_step, measure, setup, shutdown
from battery_cycler.core.models import (
    AppConfig,
    ConfigurationError,
    OUTPUT_COLUMNS,
    TestStep,
    require_step_value,
)


def _format_elapsed(seconds: float) -> str:
    """Format elapsed seconds as HH:MM:SS.mmm for console progress."""
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{int(hours):02d}:{int(minutes):02d}:{seconds:06.3f}"


def run_step(
    client,
    writer: csv.writer | None,
    output_file,
    config: AppConfig,
    step: TestStep,
    phase_id: int,
    run_started_at: float,
    *,
    emit_console: bool = True,
) -> None:
    remote_configure = getattr(client, "configure_step", None)
    applied_compliance = (
        remote_configure(config, step)
        if remote_configure is not None
        else configure_step(client, config, step)
    )
    print(
        f"[{_format_elapsed(time.monotonic() - run_started_at)}] "
        f"Step {phase_id}: mode={step.mode}, duration={step.duration:g} s"
        + (
            ""
            if applied_compliance is None
            else f", applied compliance={applied_compliance:.9g}"
        ),
        file=sys.stderr,
    )

    started_at = time.monotonic()
    next_sample_at = started_at
    compliance_t = require_step_value(step, "compliance_t")
    compliance_started_at: float | None = None
    mode = step.mode
    limit_started_at: float | None = None

    while True:
        now = time.monotonic()
        if mode not in {"CSWL", "VSWL"} and step.duration >= 0.0 and now - started_at >= step.duration:
            print(
                f"[{_format_elapsed(time.monotonic() - run_started_at)}] "
                f"Step {phase_id}: duration reached",
                file=sys.stderr,
            )
            return

        if now < next_sample_at:
            time.sleep(next_sample_at - now)

        remote_measure = getattr(client, "measure", None)
        measurement = remote_measure(mode) if remote_measure is not None else measure(client, mode)
        sampled_at = time.monotonic()
        timestamp = f"{time.time():.3f}"
        if writer is not None:
            writer.writerow(
                (
                    timestamp,
                    phase_id,
                    measurement.state,
                    f"{measurement.current:.12g}",
                    f"{measurement.voltage:.12g}",
                )
            )
        if output_file is not None:
            output_file.flush()
        if emit_console:
            print(
                json.dumps(
                {
                    "time": round(sampled_at - run_started_at, 3),
                    "timestamp": float(timestamp),
                    "idphase": phase_id,
                    "state": measurement.state,
                    "current": measurement.current,
                    "voltage": measurement.voltage,
                },
                separators=(",", ":"),
                    allow_nan=False,
                )
            )

        if mode in {"CURR", "VOLT"} and step.duration >= 0.0:
            tripped = measurement.state in {"VLIM", "ILIM"}
            if tripped:
                if compliance_started_at is None:
                    compliance_started_at = sampled_at
                
                if (
                    compliance_t is not None
                    and sampled_at - compliance_started_at >= compliance_t
                ):
                    print(
                        f"[{_format_elapsed(time.monotonic() - run_started_at)}] "
                        f"Step {phase_id}: compliance time limit reached",
                        file=sys.stderr,
                    )
                    return

                if measurement.state == "VLIM":
                    if abs( measurement.current ) < step.compliance_lim:
                        print(
                            f"[{_format_elapsed(time.monotonic() - run_started_at)}] "
                            f"Step {phase_id}: current compliance_lim exceeded",
                            file=sys.stderr,
                        )
                        return
                elif measurement.state == "ILIM":
                    if abs( measurement.voltage ) < step.compliance_lim:
                        print(
                            f"[{_format_elapsed(time.monotonic() - run_started_at)}] "
                            f"Step {phase_id}: voltage compliance_lim exceeded",
                            file=sys.stderr,
                        )
                        return
            else:
                compliance_started_at = None

        if mode in {"CSWL", "VSWL"}:
            controlled = measurement.voltage if mode == "CSWL" else measurement.current
            if abs(controlled) < require_step_value(step, "compliance_lim"):
                print(f"Step {phase_id}: {mode} cutoff reached", file=sys.stderr)
                return
            if limit_started_at is not None and sampled_at - limit_started_at >= compliance_t:
                print(f"Step {phase_id}: {mode} time limit reached", file=sys.stderr)
                return
        elif mode in {"VOLT", "CURR"}:
            # A read can finish after the phase deadline; duration takes priority.
            if step.duration >= 0.0 and sampled_at - started_at >= step.duration:
                print(f"Step {phase_id}: duration reached", file=sys.stderr)
                return
            controlled = measurement.current if mode == "VOLT" else measurement.voltage
            lower = require_step_value(step, "meas_lb")
            upper = require_step_value(step, "meas_up")
            limit = None
            if controlled > upper:
                limit = upper
            elif controlled < lower:
                limit = lower
            if limit is not None:
                limit_step = replace(
                    step,
                    mode="CURR" if mode == "VOLT" else "VOLT",
                    source=limit,
                    compliance=(
                        step.sw_compliance if step.sw_compliance is not None
                        else (config.voltage_compliance if mode == "VOLT"
                              else config.current_compliance)
                    ),
                )
                next_mode = "CSWL" if mode == "VOLT" else "VSWL"
                remote_configure = getattr(client, "configure_step", None)
                if remote_configure is not None:
                    remote_configure(config, limit_step, measurement_state=next_mode)
                else:
                    configure_step(client, config, limit_step)
                mode = next_mode
                limit_started_at = time.monotonic()
                print(
                    f"Step {phase_id}: {mode}, source={limit:.9g}",
                    file=sys.stderr,
                )

        next_sample_at = max(
            next_sample_at + config.sampling_time, time.monotonic()
        )


_run_step = run_step  # compatibility for callers that used the previous private name


def testing(
    client: ScpiClient,
    config: AppConfig,
    steps: Sequence[TestStep],
    output_path: Path,
    run_started_at: float,
) -> None:
    """Execute all profile steps and stream measurements to the output CSV."""
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_file = output_path.open("w", encoding="utf-8", newline="")
    except OSError as exc:
        raise ConfigurationError(f"Unable to create output file {output_path}: {exc}") from exc

    print(f"Writing measurements to {output_path}", file=sys.stderr)
    with output_file:
        writer = csv.writer(output_file)
        writer.writerow(OUTPUT_COLUMNS)
        output_file.flush()
        for phase_id, step in enumerate(steps, start=1):
            if step.mode == "STOP":
                print(
                    f"[{_format_elapsed(time.monotonic() - run_started_at)}] "
                    f"Step {phase_id}: STOP requested",
                    file=sys.stderr,
                )
                break
            run_step(
                client, writer, output_file, config, step, phase_id, run_started_at
            )


def run_test(config: AppConfig, steps: Sequence[TestStep], output_path: Path) -> None:
    """Run instrument setup, battery testing, and guaranteed shutdown."""
    client: ScpiClient | None = None
    active_error: BaseException | None = None
    run_started_at = time.monotonic()
    try:
        client = setup(config)
        testing(client, config, steps, output_path, run_started_at)
    except BaseException as exc:
        active_error = exc
        raise
    finally:
        try:
            shutdown(client)
        except Exception as shutdown_error:
            if active_error is None:
                raise
            print(f"ERROR during shutdown: {shutdown_error}", file=sys.stderr)
