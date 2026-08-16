_INPUT_HISTORY = []


def add_history(value):
    _INPUT_HISTORY.append(value)


def history_values():
    return tuple(_INPUT_HISTORY)


def restore_history(values):
    _INPUT_HISTORY[:] = values
