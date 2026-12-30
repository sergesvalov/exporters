"""All parts of the exporter as one object for the tests: a name is read from the part that has it and, when a test replaces it, replaced in every part that uses it."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import weather_common  # noqa: E402
import weather_exporter  # noqa: E402
import weather_forecast  # noqa: E402
import weather_radar  # noqa: E402
import weather_school  # noqa: E402
import weather_services  # noqa: E402

PARTS = (weather_exporter, weather_radar, weather_forecast, weather_school, weather_services, weather_common)


class Parts:
    @property
    def __dict__(self):  # unittest.mock.patch.object looks here for what it has to put back
        return {k: v for part in PARTS for k, v in vars(part).items()}

    def __getattr__(self, name):
        for part in PARTS:
            if name in vars(part):
                return vars(part)[name]
        raise AttributeError(name)

    def __setattr__(self, name, value):
        having = [part for part in PARTS if name in vars(part)]
        if not having:
            raise AttributeError(name)
        for part in having:
            setattr(part, name, value)


wx = Parts()
