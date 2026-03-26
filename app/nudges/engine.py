"""Nudge engine: graph traversal → study recommendations."""

from app.graph.queries import get_critical_path, get_upcoming_deadlines, get_conflicts


def generate_nudges(student_id: str) -> list[dict]:
    """Generate study nudges by analyzing the student's academic DAG."""
    nudges = []

    # 1. Critical path nudges
    critical_path = get_critical_path(student_id)
    if critical_path:
        first = critical_path[0]
        last = critical_path[-1]
        nudges.append({
            "type": "critical_path",
            "priority": "high",
            "title": f"Critical chain: {first.get('title', 'Unknown')}",
            "body": (
                f"This leads to {last.get('title', 'Unknown')} "
                f"on {last.get('date', '?')}. "
                f"Start here — it's the longest dependency chain."
            ),
            "items": critical_path,
        })

    # 2. Upcoming deadline nudges
    upcoming = get_upcoming_deadlines(student_id, days=7)
    for item in upcoming[:5]:
        urgency = "high" if item["type"] == "exam" else "normal"
        nudges.append({
            "type": "deadline",
            "priority": urgency,
            "title": f"{item['course']}: {item['title']}",
            "body": f"{item['type'].title()} on {item['date']}",
            "course": item["course"],
        })

    # 3. Conflict nudges
    conflicts = get_conflicts(student_id)
    for conflict in conflicts[:3]:
        nudges.append({
            "type": "conflict",
            "priority": "high",
            "title": "Schedule conflict detected",
            "body": (
                f"'{conflict['item1']['title']}' overlaps with "
                f"'{conflict['item2']['title']}'"
            ),
        })

    return nudges
