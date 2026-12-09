"""Generate the deterministic synthetic observation batch."""
import numpy as np


def observation(i, rng):
    flow = rng.uniform(0.3, 28)
    pressure = rng.uniform(2, 58)
    soil = rng.uniform(-9, 22)
    age = rng.uniform(1, 13)
    loss = flow > 21 and pressure > 36 or flow > 26
    return {"night_flow": flow, "pressure_drop": pressure, "soil_delta": soil, "meter_age": age, "confirmed_loss": int(loss)}


def sample_rows():
    rng = np.random.default_rng(562)
    rows = []
    for i in range(180):
        measurements = observation(i, rng)
        values = {key: value.item() if isinstance(value, np.generic) else value for key, value in measurements.items()}
        rows.append({"id": f"irrigat-{i + 1:03d}", **values})
    return rows
