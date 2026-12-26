"""The two kinds of errors whose message is written for the user."""


class InputError(ValueError):
    """The SQL or an option can't be used as it is."""


class NotPossibleError(RuntimeError):
    """The check can't run or can't be finished on this computer."""
