def match_events(*events):
    """
    Match a request according events
    """

    def wrapper(request):
        return set(events) & set(request.json().get("jsons", []))

    return wrapper


def batch_response(*events: tuple[int, str]) -> dict:
    """
    The body of a response of the batch API of the intake

    Args:
        events: tuple[int, str]: For each event, its status and its id, or its error
            code if it is refused
    """
    results: list[dict] = [
        {"status": status, "data": {"id": value}}
        if status < 400
        else {"status": status, "error": {"code": value, "message": "Refused"}}
        for status, value in events
    ]
    event_ids = [value for status, value in events if status < 400]
    return {
        "event_ids": event_ids,
        "errors": len(event_ids) < len(events),
        "summary": {
            "total": len(events),
            "success": len(event_ids),
            "error": len(events) - len(event_ids),
        },
        "results": results,
    }
