"""Load and check the TOML configuration."""
import tomllib
from dataclasses import dataclass, field

from .controller import Settings


@dataclass(frozen=True)
class Config:
    fronius_host: str
    wallbox_host: str
    password: str = field(repr=False)
    control: Settings = Settings()
    fronius_port: int = 502
    meter_unit: int = 200
    wallbox_port: int = 502
    failsafe_current_a: int = 6
    dry_run: bool = True
    test_surplus_w: float | None = None
    interval_s: float = 2.0
    stale_after_s: float = 10.0
    web_host: str = "0.0.0.0"
    web_port: int = 8080

    def __post_init__(self):
        if len(self.password) < 8 or self.password == "change-me":
            raise ValueError("web.password must be changed and have 8+ characters")
        if not isinstance(self.dry_run, bool):
            raise ValueError("service.dry_run must be true or false")
        if self.test_surplus_w is not None and not 0 <= self.test_surplus_w <= 25000:
            raise ValueError("service.test_surplus_w must be 0 to 25000")
        if not 0 <= self.failsafe_current_a <= 16:
            raise ValueError("wallbox.failsafe_current_a must be 0 to 16")
        # The wallbox needs an alive signal within 10 s at its default timeout.
        if not 1 <= self.interval_s <= 4:
            raise ValueError("service.interval_s must be 1 to 4")
        if not self.interval_s <= self.stale_after_s <= 30:
            raise ValueError("service.stale_after_s must be interval_s to 30")


KEYS = {
    "fronius": {"host": "fronius_host", "port": "fronius_port", "meter_unit": "meter_unit"},
    "wallbox": {"host": "wallbox_host", "port": "wallbox_port",
                "failsafe_current_a": "failsafe_current_a"},
    "service": {"dry_run": "dry_run", "test_surplus_w": "test_surplus_w",
                "interval_s": "interval_s",
                "stale_after_s": "stale_after_s"},
    "web": {"host": "web_host", "port": "web_port", "password": "password"},
}


def parse(data):
    data = dict(data)
    values = {"control": Settings(**data.pop("control", {}))}
    for section, content in data.items():
        for key, value in content.items():
            if key not in KEYS.get(section, {}):
                raise ValueError(f"unknown setting {section}.{key}")
            values[KEYS[section][key]] = value
    return Config(**values)


def load(path):
    with open(path, "rb") as file:
        return parse(tomllib.load(file))
