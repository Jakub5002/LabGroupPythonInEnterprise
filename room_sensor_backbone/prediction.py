from datetime import datetime, timedelta
from statistics import median

def _fit_line(xs: list[float], ys: list[float]) -> tuple[float, float]:
    x_mean = sum(xs) / len(xs)
    y_mean = sum(ys) / len(ys)
    denominator = sum((x - x_mean) ** 2 for x in xs)
    slope = (sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys)) / denominator
             if denominator else 0.0)
    return slope, y_mean - slope * x_mean


def _integer(value, label: str, minimum: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{label} must be an integer >= {minimum}.")


def predict_points(points: list[dict], short_horizon: int = 3, long_horizon: int = 10,
                   short_window: int = 5) -> dict:
   
    #short = trend of the last short window ~ last 3 
    #long  = trend of all points 
    _integer(short_horizon, "short_horizon", 1)
    _integer(long_horizon, "long_horizon", short_horizon)
    _integer(short_window, "short_window", 2)
    if len(points) < 2:
        raise ValueError("At least two points are required for prediction.")

    observed = []
    for point in points:
        instant = datetime.fromisoformat(point["time"])
        if instant.utcoffset() is None:
            raise ValueError("Prediction timestamps must include a timezone.")
        observed.append((instant, float(point["value"])))
    observed.sort(key=lambda item: item[0])

    gaps = [(b[0] - a[0]).total_seconds() for a, b in zip(observed, observed[1:])]
    gaps = [g for g in gaps if g > 0]
    interval = median(gaps) if gaps else 1.0

    origin = observed[0][0]
    xs = [(t - origin).total_seconds() for t, _ in observed]
    ys = [v for _, v in observed]

    n = min(short_window, len(xs))
    short_slope, short_icpt = _fit_line(xs[-n:], ys[-n:])
    long_slope, long_icpt = _fit_line(xs, ys)

    def forecast(slope: float, intercept: float, horizon: int) -> list[dict]:
        return [{
            "time": (observed[-1][0] + timedelta(seconds=interval * k)).isoformat(),
            "value": intercept + slope * (xs[-1] + interval * k),
        } for k in range(1, horizon + 1)]

    return {
        "model": "linear_regression",
        "training_points": len(points),
        "interval_seconds": interval,
        "short_window": n,
        "short_slope_per_second": short_slope,
        "long_slope_per_second": long_slope,
        "short": forecast(short_slope, short_icpt, short_horizon),
        "long": forecast(long_slope, long_icpt, long_horizon),
    }