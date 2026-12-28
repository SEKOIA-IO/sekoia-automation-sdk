"""Follow the events of a chunk through the answers of the batch API of the intake."""

from collections.abc import Callable, Iterable
from typing import Any, NamedTuple


class Refusal(NamedTuple):
    """The refusal of one event of a batch"""

    status: int
    code: str

    def __str__(self) -> str:
        return f"HTTP {self.status} {self.code}".rstrip()


class BatchResults(NamedTuple):
    """
    The events of a batch, sorted by result

    An event is designated by its index in the request.
    """

    accepted: dict[int, str]  # with the id the intake gave to the event
    retryable: dict[int, Refusal]
    discarded: dict[int, Refusal]


def sort_batch_results(
    payload: Any, nb_events: int, is_retryable: Callable[[int], bool]
) -> BatchResults | None:
    """
    Sort the events of a batch by the result the intake gave to each of them

    The intake answers one entry per event in `results`, in the order of the request,
    and the ids of the accepted ones in `event_ids`, in the same order.

    Args:
        payload: Any: The decoded response of the intake
        nb_events: int: The number of events in the request
        is_retryable: Callable[[int], bool]: Tell whether an event refused with this
            status may be accepted later

    Returns:
        BatchResults | None: None if the response does not tell the result of each
            event in a consistent way
    """
    if not isinstance(payload, dict):
        return None

    results, event_ids = payload.get("results"), payload.get("event_ids")
    if (
        not isinstance(results, list)
        or not isinstance(event_ids, list)
        or len(results) != nb_events
    ):
        return None

    accepted: list[int] = []
    # The ids of the accepted events according to `results`, None when not given
    result_ids: list[Any] = []
    retryable: dict[int, Refusal] = {}
    discarded: dict[int, Refusal] = {}
    for index, result in enumerate(results):
        status = result.get("status") if isinstance(result, dict) else None
        if not isinstance(status, int) or isinstance(status, bool):
            return None

        if status < 400:
            accepted.append(index)
            data = result.get("data")
            result_ids.append(data.get("id") if isinstance(data, dict) else None)
            continue

        error = result.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        refusal = Refusal(status, code if isinstance(code, str) else "")
        (retryable if is_retryable(status) else discarded)[index] = refusal

    if len(accepted) != len(event_ids) or any(
        not isinstance(event_id, str) or result_id not in (None, event_id)
        for event_id, result_id in zip(event_ids, result_ids, strict=True)
    ):
        return None

    return BatchResults(
        dict(zip(accepted, event_ids, strict=True)), retryable, discarded
    )


class ChunkPush:
    """
    The progress of the push of a chunk of events, from one attempt to the next

    Each event is pending until the intake accepts it or refuses it for good.
    """

    def __init__(self, events: Iterable[Any]) -> None:
        # The events are designated by their index in the chunk
        self._pending: dict[int, Any] = dict(enumerate(events))
        self._accepted: dict[int, str] = {}
        self._unsorted_ids: list[str] = []

    @property
    def pending(self) -> list[Any]:
        """The events to send, in the order of the chunk"""
        return list(self._pending.values())

    @property
    def nb_pending(self) -> int:
        return len(self._pending)

    @property
    def event_ids(self) -> list[str]:
        """The ids of the accepted events, in the order of the chunk"""
        return [
            self._accepted[index] for index in sorted(self._accepted)
        ] + self._unsorted_ids

    def settle(self, results: BatchResults) -> None:
        """Keep pending only the events that may be accepted later"""
        indexes = list(self._pending)
        for position, event_id in results.accepted.items():
            self._accepted[indexes[position]] = event_id
        self._pending = {
            indexes[position]: self._pending[indexes[position]]
            for position in results.retryable
        }

    def settle_all(self, event_ids: list[str]) -> None:
        """End the push when the intake does not tell the result of each event"""
        if len(event_ids) == len(self._pending):
            # Every pending event is accepted: their ids are in the same order
            self._accepted.update(zip(self._pending, event_ids, strict=True))
        else:
            self._unsorted_ids.extend(event_ids)
        self._pending = {}
