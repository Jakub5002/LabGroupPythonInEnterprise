"""Orchestrate one acquisition session; keep the data flow visible.

This is the effectful outer layer: time, logging and files belong here. Small
transformations stay in streaming.py. No web server or plot loop is started.
"""
from datetime import datetime, timezone
from itertools import islice
import logging
from pathlib import Path
import time

from recording import append_reading, create_session, serialisable_config, write_snapshot
from simulation import simulate_sensors
from streaming import build_snapshot, rolling_windows, select_calibrated
from trend_analysis import add_trends
from visualisation_config import DEFAULTS
from calibration import calibrate_reading
from streaming import build_snapshot, rolling_windows, select_calibrated, SeriesWindows

LOGGER = logging.getLogger(__name__)


def run_simulation(config: dict) -> Path:
    """Run until a count limit or Ctrl+C; archive raw data before processing it."""
    session = create_session(config)
    raw_path = session / "raw.jsonl"

    alert_logger = logging.getLogger("alert")
    alert_logger.propagate = False
    alert_handler = logging.FileHandler(session / "alert.log", encoding="utf-8")
    alert_handler.setFormatter(logging.Formatter("%(levelname)s | %(message)s"))
    alert_logger.setLevel(logging.WARNING)
    alert_logger.addHandler(alert_handler)

    LOGGER.info("Recording session: %s", session)
    print(f"Session: {session}", flush=True)
    print("First reading arrives after its configured interval. Stop with Ctrl+C.", flush=True)
    print(f'Offline analysis: python run.py "{session / "offline_config.json"}"', flush=True)

    count = 0  # Counts ALL raw records, not just the selected plot series.
    selected_count = 0
    started = time.monotonic()
    status = "running"
    metadata = {"started_at": datetime.now(timezone.utc).isoformat(),
                "config": serialisable_config(config), "status": status,
                "records_saved": 0, "selected_records": 0}
    snapshot = build_snapshot([], config["selection"], config["calibration"],
                              config["stream"]["window_size"])
    view = config.get("visualisation", DEFAULTS)
    identity = tuple(config["selection"][k] for k in ("room", "sensor_id", "metric"))
    selected_sensor = next(sensor for sensor in config["simulation"]["sensors"]
                           if tuple(sensor[k] for k in ("room", "sensor_id", "metric")) == identity)
    
    size = config["stream"]["window_size"]
    all_series = SeriesWindows(size)
    NO_CAL = {"enabled": False, "scale": 1.0, "offset": 0.0}
    intervals = {(s["room"], s["sensor_id"], s["metric"]): s["interval_seconds"]
                 for s in config["simulation"]["sensors"]}

    key_threshold_map = {(sensor["room"],sensor["sensor_id"],sensor["metric"]) : 
                         sensor["high_threshold"] if "high_threshold" in sensor else None 
                         for sensor in config["simulation"]["sensors"]}

    def publish_series(key):
        """Osobny latest.<stacja>.<metryka>.json w tym samym formacie co latest.json."""
        room, sensor_id, metric = key
        cal = config["calibration"] if key == identity else NO_CAL
        selection = {"room": room, "sensor_id": sensor_id, "metric": metric}
        doc = add_trends(build_snapshot(all_series.window(key), selection, cal, size),
                         view["moving_average_samples"])
        doc.update(schema_version=1, source_mode="simulation", status=status,
                   records_saved=count, selected_records=len(all_series.windows[key]),
                   started_at=metadata["started_at"],
                   published_at=datetime.now(timezone.utc).isoformat(),
                   expected_interval_seconds=intervals[key])
        write_snapshot(session / f"latest.{sensor_id}.{metric}.json", doc)

    def publish():
        """One writer publishes a complete bounded snapshot; no browser is involved."""
        document = add_trends(snapshot, view["moving_average_samples"])
        document.update(schema_version=1, source_mode="simulation", status=status,
                        records_saved=count, selected_records=selected_count,
                        started_at=metadata["started_at"],
                        published_at=datetime.now(timezone.utc).isoformat(),
                        expected_interval_seconds=selected_sensor["interval_seconds"])
        write_snapshot(session / "latest.json", document)

    write_snapshot(session / "session.json", metadata)
    publish()
    print(f'Dashboard: python -m streamlit run dashboard.py --server.address=127.0.0.1 -- "{session / "latest.json"}"', flush=True)
    source = simulate_sensors(config["simulation"]["sensors"])
    limit = config["simulation"]["max_readings"]
    incoming = source if limit is None else islice(source, limit)
    try:
        # Exclusive creation protects an existing archive; this handle stays open.
        with raw_path.open("x", encoding="utf-8", newline="\n") as output:
            def record_incoming():
                """A deliberate side-effecting generator: record, then pass through."""
                nonlocal count
                for raw in incoming:
                    append_reading(output, raw, config["recording"]["fsync"])
                    count += 1
                    key = (raw["room"], raw["sensor_id"], raw["metric"])
                    cal = config["calibration"] if key == identity else NO_CAL
                    row = calibrate_reading(raw, cal["scale"], cal["offset"]) if cal["enabled"] else raw
                    all_series.add(row)
                    publish_series(key)
                    threshold = key_threshold_map.get(key)
                    if threshold is not None and raw["value"] > threshold:
                        alert_logger.warning(
                                "measurement_time=%s | room=%s | station=%s | metric=%s | " 
                                "value=%.3f %s | threshold=%.3f %s",
                                raw["time"], raw["room"], raw["sensor_id"], raw["metric"], 
                                raw["value"], raw["unit"], threshold, raw["unit"],
                            )
                    # DEBUG is optional; raw.jsonl is the data, not this text log.
                    LOGGER.debug("Recorded %s / %s / %s", raw["room"],
                                 raw["sensor_id"], raw["metric"])
                    yield raw

            # The raw archive is UPSTREAM of selection: other sensors are not lost.
            selected = select_calibrated(record_incoming(), config["selection"],
                                         config["calibration"])
            windows = rolling_windows(selected, config["stream"]["window_size"])
            for window in windows:
                selected_count += 1
                snapshot = build_snapshot(window, config["selection"], config["calibration"],
                                          config["stream"]["window_size"])
                publish()
                last = window[-1]
                print(f'{last["time"]} | {last["metric"]}={last["value"]:.3f} '
                      f'{last["unit"]} | window n={len(window)} '
                      f'mean={snapshot["summary"]["mean"]:.3f}', flush=True)
        status = "completed"  # The finite prefix was exhausted normally.
    except KeyboardInterrupt:
        status = "interrupted"
        LOGGER.info("Ctrl+C received; closing the current recording.")
    except Exception as error:
        status = "failed"
        metadata["error"] = f"{type(error).__name__}: {error}"
        raise  # A storage/processing error must produce a non-zero exit status.
    finally:
        alert_logger.removeHandler(alert_handler)
        alert_handler.close()
        source.close()
        metadata.update(status=status, records_saved=count, selected_records=selected_count,
                        finished_at=datetime.now(timezone.utc).isoformat(),
                        elapsed_seconds=time.monotonic() - started)
        # Preserve an original failure even if a full disk prevents final metadata.
        try:
            write_snapshot(session / "session.json", metadata)
            publish()
            for key in list(all_series.windows):
                publish_series(key)
        except OSError:
            if status != "failed":
                raise
            LOGGER.exception("Could not write final metadata; raw data may still be readable.")
    print(f"Saved {count} raw readings; {selected_count} selected. Status: {status}.", flush=True)
    LOGGER.info("Session %s: %d raw readings saved", status, count)
    return session
