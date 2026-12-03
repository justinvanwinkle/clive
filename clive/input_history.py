import threading


class InputHistory:
    """Own the input history for one Clive session."""

    def __init__(self, values=()):
        self._values = list(values)
        self._lock = threading.Lock()

    def add(self, value):
        with self._lock:
            self._values.append(value)

    def values(self):
        with self._lock:
            return tuple(self._values)

    def __len__(self):
        with self._lock:
            return len(self._values)

    def find_before(self, query, stop):
        """Return the newest (index, value) containing query before stop."""
        with self._lock:
            end = min(stop, len(self._values))
            for index in range(end - 1, -1, -1):
                value = self._values[index]
                if query in value:
                    return index, value
        return None

    def replace(self, values):
        with self._lock:
            self._values[:] = values
