"""A read-only Streamlit page. Start it with `python -m streamlit run dashboard.py`.

Never import or call simulate_sensors here: UI reruns must not own acquisition.
The only retained data is one bounded, last-good snapshot per browser session.
"""
from datetime import datetime, timezone
from pathlib import Path
import sys

import streamlit as st
import altair as alt
import pandas as pd

from dashboard_support import chart_columns, freshness, read_snapshot, compare_columns, find_series_snapshots, summary_columns, parse_alert_entry, style_alert
from prediction import predict_points

ROOT = Path(__file__).resolve().parent
st.set_page_config(page_title="Room sensors", layout="wide")
st.title("Room sensor monitor")
st.caption("Read-only dashboard · one selected measurement series · calculations supplied by the collector")
log_station = None
log_metric = None
log_limit = 100
CURVE_COLORS = {"Measurement": "#0072B2", "Moving average": "#D55E00", "Linear trend": "#009E73"}

# A new session appears after a full rerun. Do not silently switch the chosen run.
with st.sidebar:
    st.header("Data and display")
    st.button("Rescan session folders")
    candidates = [ROOT / "data" / "dashboard_demo.json"]
    candidates += sorted((ROOT / "output" / "sessions").glob("*/latest.json"), reverse=True)
    candidates += sorted((ROOT / "output").glob("*.latest.json"))
    supplied_path = sys.argv[1] if len(sys.argv) == 2 else ""
    choice = st.selectbox("Snapshot source", ["Custom path"] + [str(p.relative_to(ROOT)) for p in candidates],
                          index=0 if supplied_path else 1, key="snapshot_choice")
    if choice == "Custom path":
        text = st.text_input("Snapshot path", value=supplied_path, key="snapshot_path")
        path = (ROOT / Path(text).expanduser()).resolve() if text.strip() else None
    else:
        path = (ROOT / choice).resolve()
    st.caption("Relative paths start beside dashboard.py. Custom paths can be absolute.")
    paused = st.checkbox("Pause display updates", key="paused")
    interval = st.selectbox("Refresh interval (seconds)", [1, 2, 5], key="refresh_seconds")
    refresh_once = st.button("Read once now")
    show_average = st.checkbox("Show moving average", value=True, key="show_average")
    show_trend = st.checkbox("Show linear trend", value=True, key="show_trend")
    temp_unit = st.radio("Temperature unit", ["°C", "°F", "K"], key="temp_unit", horizontal=True)
    view_mode = st.radio(
        "View",
        ["Single series", "Station (all metrics)", "Compare stations", "Metric summary", "Session logs"],
        key="view_mode",
    )
    chosen_paths, compare_metric, station_paths, summary_paths, summary_metric = [], None, {}, [], None
    if view_mode == "Station (all metrics)":
        found = find_series_snapshots(path.parent) if path else {}
        stations = sorted({s for s, _ in found})
        if stations:
            station = st.selectbox("Station", stations, key="station")
            station_paths = {m: p for (s, m), p in sorted(found.items()) if s == station}
    if view_mode == "Compare stations":
        found = find_series_snapshots(path.parent) if path else {}
        metrics = sorted({m for _, m in found})
        if metrics:
            compare_metric = st.selectbox("Metric", metrics, key="compare_metric")
            stations = sorted(s for s, m in found if m == compare_metric)
            picked = st.multiselect("Stations", stations, default=stations[:2], key="stations")
            chosen_paths = [found[(s, compare_metric)] for s in picked]
    if view_mode == "Metric summary":
        found = find_series_snapshots(path.parent) if path else {}
        metrics = sorted({m for _, m in found})
        if metrics:
            summary_metric = st.selectbox("Metric", metrics, key="summary_metric")
            summary_paths = [p for (_, m), p in sorted(found.items()) if m == summary_metric]
    if view_mode == "Single series" and path:
        found = find_series_snapshots(path.parent)
        if found:
            stations = sorted({s for s, _ in found})
            station = st.selectbox("Station", stations, key="single_station")
            metrics = sorted(m for s, m in found if s == station)
            metric = st.selectbox("Metric", metrics, key="single_metric")
            path = found[(station, metric)]
    if view_mode == "Session logs":
        found = find_series_snapshots(path.parent) if path else {}
        stations = sorted({sensor_id for sensor_id, _ in found})
        if stations:
            log_station = st.selectbox("Station", stations, key="logs_station")
            metrics = sorted({metric for sensor_id, metric in found if sensor_id == log_station})
            log_metric = st.selectbox("Metric", ["All metrics", *metrics], 
                                      key=f"logs_metric_{log_station}")
            log_limit = st.number_input("Latest logs to show", 
                                        min_value=1, max_value=500, value=100, step=10, key="logs_limit")

            
    st.caption("Pause affects this browser only. It does not stop the collector.")

# Changing the source must never show cached data from a different session.
if st.session_state.get("active_path") != str(path):
    st.session_state.active_path = str(path)
    st.session_state.last_good = None
    st.session_state.read_problem = None
if refresh_once:
    st.session_state.read_once = True


def number_text(value, digits=3):
    """Display undefined statistics as a dash, not as a numerical zero."""
    return "—" if value is None else f"{value:.{digits}f}"

def prediction_chart(points, forecast, metric, unit):
    def part(items, name):
        return pd.DataFrame({
            "Time (UTC)": pd.to_datetime([p["time"] for p in items], format="ISO8601", utc=True),
            "Value": [p["value"] for p in items],
            "Series": name,
        })
    frame = pd.concat([part(points, "Measurement"),
                       part(forecast["short"], "Prediction short"),
                       part(forecast["long"], "Prediction long")], ignore_index=True)
    return (alt.Chart(frame).mark_line(point=True)
            .encode(x=alt.X("Time (UTC):T", title="Recorded time"),
                    y=alt.Y("Value:Q", scale=alt.Scale(zero=False), title=f"{metric} [{unit}]"),
                    color=alt.Color("Series:N", title=None))
            .properties(height=370))



@st.fragment(run_every=None if paused else interval)
def display_snapshot():
    """Refresh only the view. Failed reads keep an explicitly labelled old plot."""
    if path is None:
        st.info("Choose a snapshot or paste the path printed by the collector.")
        return
    forced = st.session_state.pop("read_once", False)
    if not paused or forced:
        try:
            st.session_state.last_good = read_converted(path)
            st.session_state.read_problem = None
        except NotImplementedError as error:
            st.info(f"Student task: {error}")
            return
        except (OSError, ValueError) as error:
            st.session_state.read_problem = str(error)

    snapshot = st.session_state.last_good
    if paused:
        st.info("Display paused. The collector continues independently. Use 'Read once now' for a single refresh.")
    if st.session_state.read_problem:
        st.warning("Snapshot unavailable; keeping the last valid view. " + st.session_state.read_problem)
    if snapshot is None:
        st.info("No snapshot loaded yet. Start the collector, or select the offline demo.")
        return

    series = snapshot["series"]
    st.subheader(f'{series["room"]} / {series["sensor_id"]} / {series["metric"]}')
    level, message = freshness(snapshot, datetime.now(timezone.utc))
    getattr(st, level)(message)
    st.caption(f"Source: {path}")
    if snapshot.get("analysis_note"):
        st.warning("Trend analysis is unfinished: " + snapshot["analysis_note"])
    if not snapshot["points"]:
        st.info("This snapshot contains no selected measurements yet.")
        return

    summary, unit = snapshot["summary"], series["unit"]
    analysis = snapshot.get("analysis")
    slope = analysis["trend"]["slope_per_minute"] if analysis else None
    cards = st.columns(4)
    cards[0].metric(f"Latest [{unit}]", number_text(snapshot["points"][-1]["value"]))
    cards[1].metric(f"Window mean [{unit}]", number_text(summary["mean"]))
    cards[2].metric("Points in window", str(summary["count"]))
    cards[3].metric(f"Trend [{unit}/min]", number_text(slope, 4))
    st.caption("The slope describes this window; it is not a forecast or a significance test.")

    try:
        columns = chart_columns(snapshot)
    except NotImplementedError as error:
        st.info(f"Student task: {error}")
        return
    curves = ["Measurement"]
    if show_average and "Moving average" in columns:
        curves.append("Moving average")
    if show_trend and "Linear trend" in columns:
        curves.append("Linear trend")
    st.line_chart(columns, x="Time (UTC)", y=curves,
                  x_label="Recorded time", y_label=f'{series["metric"]} [{unit}]', height=370,
                  color=[CURVE_COLORS[curve] for curve in curves])
    st.caption("Recorded timestamps determine spacing. Hover for exact values; chart timezone display can depend on your browser.")
    st.subheader("Prediction short and long")
    try:
        forecast = predict_points(snapshot["points"], short_horizon=3, long_horizon=10, short_window=5)
    except ValueError as error:
        st.info(f"Prediction unavailable: {error}")
    else:
        st.altair_chart(prediction_chart(snapshot["points"], forecast, series["metric"], unit),
                        use_container_width=True)
    st.write(f'Median: {number_text(summary["median"])} {unit} · '
             f'Min–max: {number_text(summary["minimum"])}–{number_text(summary["maximum"])} {unit} · '
             f'Sample SD: {number_text(summary["sample_sd"])} {unit}')
    st.caption(f'Last measurement: {snapshot["points"][-1]["time"]} | '
               f'Raw records at publication: {snapshot.get("records_saved", "unknown")} | '
               f'Selected records: {snapshot.get("selected_records", "unknown")}')
    with st.expander("Window data and snapshot metadata"):
        st.dataframe(columns)
        st.json({key: value for key, value in snapshot.items() if key not in {"points", "analysis"}})


@st.fragment(run_every=None if paused else interval)
def display_comparison(paths, metric):
    snaps = []
    for p in paths:
        try:
            snaps.append(read_converted(p))
        except (OSError, ValueError) as error:
            st.warning(f"{p.name}: {error}")
    if not snaps:
        st.info("Choose at least one station (needs a live session folder).")
        return
    for s in snaps:
        level, message = freshness(s, datetime.now(timezone.utc))
        getattr(st, level)(f'{s["series"]["sensor_id"]}: {message}')
    unit = snaps[0]["series"]["unit"]

    df = pd.DataFrame(compare_columns(snaps))
    stations = df["Station"].drop_duplicates().tolist()
    palette = ["#0072B2", "#D55E00", "#009E73", "#CC79A7", "#E69F00", "#56B4E9"]
    chart = (alt.Chart(df).mark_line()
            .encode(x=alt.X("Time (UTC):T", title="Recorded time"),
                    y=alt.Y("Measurement:Q", scale=alt.Scale(zero=False),
                            title=f"{metric} [{unit}]"),
                    color=alt.Color("Station:N", scale=alt.Scale(domain=stations, range=palette[:len(stations)])))
            .properties(height=370))
    st.altair_chart(chart, use_container_width=True)


@st.fragment(run_every=None if paused else interval)
def display_station(paths_by_metric):
    """One panel per metric of the selected station."""
    if not paths_by_metric:
        st.info("Choose a live session folder with at least one station.")
        return
    snaps = {}
    for metric, p in paths_by_metric.items():
        try:
            snaps[metric] = read_converted(p)
        except (OSError, ValueError) as error:
            st.warning(f"{metric}: {error}")
    if not snaps:
        return

    first = next(iter(snaps.values()))["series"]
    st.subheader(f'{first["room"]} / {first["sensor_id"]}')
    cols = st.columns(2)
    for i, (metric, snap) in enumerate(snaps.items()):
        with cols[i % 2]:
            series, unit = snap["series"], snap["series"]["unit"]
            st.markdown(f"**{metric}**")
            level, message = freshness(snap, datetime.now(timezone.utc))
            getattr(st, level)(message)
            if not snap["points"]:
                st.info("No measurements yet.")
                continue
            st.metric(f"Latest [{unit}]", number_text(snap["points"][-1]["value"]))
            try:
                columns = chart_columns(snap)
            except NotImplementedError as error:
                st.info(f"Student task: {error}")
                continue
            curves = ["Measurement"]
            if show_average and "Moving average" in columns:
                curves.append("Moving average")
            if show_trend and "Linear trend" in columns:
                curves.append("Linear trend")
            st.line_chart(columns, x="Time (UTC)", y=curves,
                          y_label=f"{metric} [{unit}]", height=260)

@st.fragment(run_every=None if paused else interval)
def display_session_logs(source_path, station_id, metric_filter, limit):
    if source_path is None or station_id is None or metric_filter is None:
        st.info("Choose a live session with at least one station.")
        return

    log_path = source_path.parent / "alert.log"
    if not log_path.is_file():
        st.info("No alert log for this session.")
        return

    station_marker = f"station={station_id} |"
    metric_marker = None if metric_filter == "All metrics" else f"metric={metric_filter} |"
    with log_path.open(encoding="utf-8") as stream:
        entries = [line.rstrip() for line in stream 
                   if station_marker in line 
                   and (metric_marker is None or metric_marker in line)]

    if entries:
        recent_entries = entries[-limit:]
        rows = [parse_alert_entry(line) for line in recent_entries]
        st.caption(f"Showing {len(rows)} latest matching log entries")
        table = pd.DataFrame(rows).style.format({"Value": "{:.2f}", "Warning threshold": "{:.2f}", 
                    "Error threshold": "{:.2f}"}).apply(style_alert, subset=["Status"])
        st.dataframe(table, hide_index=True)
    else: 
        st.info(f"No warnings for {station_id} / {metric_filter} yet.")

@st.fragment(run_every=None if paused else interval)
def display_summary(paths, metric):
    """Bar chart and table comparing min, mean, median and max across all sensors."""
    if not paths:
        st.info("Choose a live session folder with at least one station.")
        return
    snaps = []
    for p in paths:
        try:
            snaps.append(read_converted(p))
        except (OSError, ValueError) as error:
            st.warning(f"{p.name}: {error}")
    if not snaps:
        return

    unit = snaps[0]["series"]["unit"]
    st.subheader(f"Summary across all stations · {metric} [{unit}]")

    rows, table_rows = summary_columns(snaps)
    if not rows:
        st.info("No measurements recorded yet for this metric.")
        return

    stat_order = ["Min", "Mean", "Median", "Max"]
    df = pd.DataFrame(rows)
    chart = (
        alt.Chart(df)
        .mark_bar()
        .encode(
            x=alt.X("Station:N", title="Station"),
            xOffset=alt.XOffset("Stat:N", sort=stat_order),
            y=alt.Y("Value:Q", title=f"{metric} [{unit}]"),
            color=alt.Color("Stat:N", title="Statistic", sort=stat_order),
            tooltip=["Station:N", "Stat:N", alt.Tooltip("Value:Q", format=".3f")],
        )
        .properties(height=370)
    )
    st.altair_chart(chart, use_container_width=True)
    st.dataframe(pd.DataFrame(table_rows), use_container_width=True, hide_index=True)


def convert_snapshot(snapshot):
    """Return a copy with temperature values shown in the chosen unit."""
    if snapshot["series"]["metric"] != "temperature" or temp_unit == "°C":
        return snapshot

    def conv(v):
        if v is None:
            return None
        return v * 9 / 5 + 32 if temp_unit == "°F" else v + 273.15

    def conv_delta(v):   # differences (slope, SD, ...) are scaled, not shifted
        if v is None:
            return None
        return v * 9 / 5 if temp_unit == "°F" else v

    snap = dict(snapshot)
    snap["series"] = {**snapshot["series"], "unit": temp_unit}
    snap["points"] = [{**p, "value": conv(p["value"])} for p in snapshot["points"]]
    snap["summary"] = {k: (conv(v) if k in {"mean", "median", "minimum", "maximum"}
                           else conv_delta(v) if k == "sample_sd" else v)
                       for k, v in snapshot["summary"].items()}
    analysis = snapshot.get("analysis")
    if analysis:
        trend = dict(analysis["trend"])
        trend["slope_per_minute"] = conv_delta(trend["slope_per_minute"])
        snap["analysis"] = {**analysis, "trend": trend}
    return snap


def read_converted(p):
    return convert_snapshot(read_snapshot(p))


if view_mode == "Compare stations":
    display_comparison(chosen_paths, compare_metric)
elif view_mode == "Station (all metrics)":
    display_station(station_paths)
elif view_mode == "Session logs":
    display_session_logs(path, log_station, log_metric, log_limit)
elif view_mode == "Metric summary":
    display_summary(summary_paths, summary_metric)
else:
    display_snapshot()