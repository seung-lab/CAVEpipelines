"""Process exit codes mapped to the k8s Job podFailurePolicy.

FATAL is matched by an ``onExitCodes`` ``FailIndex`` rule so a known-bad chunk
fails its index immediately instead of burning the retry budget; TRANSIENT is an
ordinary failure that counts toward ``backoffLimitPerIndex``. BAD_INPUT is matched by a
``FailJob`` rule: no other chunk is worth doing until the input is put right, so the
whole layer ends at once, every worker of it. Preemption needs no code here — the
kubelet stamps the ``DisruptionTarget`` condition and the ``Ignore`` rule keeps it off
the budget.
"""

SUCCESS = 0
TRANSIENT = 1
FATAL = 42
BAD_INPUT = 43


class FatalChunkError(Exception):
    """Raised for a non-transient chunk failure (a bug, one bad chunk), not infra."""


class BadInputError(FatalChunkError):
    """Raised for input that breaks what the workload relies on, with a line that says
    what is wrong and where. It ends the layer: the harness exits `BAD_INPUT`."""
