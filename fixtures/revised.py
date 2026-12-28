"""Controlled alternatives for a reviewer-requested revision."""


def search(rows, owner, keys):
    buckets = {key: [] for key in keys}
    for user, code, value in rows:
        if user == owner and code in buckets:
            buckets[code].append(value)
    result = []
    for key in keys:
        result.extend(buckets[key])
    return result


def report(rows, owner):
    credits = debits = 0
    for user, amount in rows:
        if user != owner:
            continue
        if amount < 0:
            debits += amount
        else:
            credits += amount
    return credits, debits


def sort(tasks):
    # The two integer fields already have the required tuple ordering.
    return sorted(tasks)


def regression_search(search):
    rows = [("A", 1, 8), ("B", 1, 9), ("A", 2, 7), ("A", 1, 0)]
    assert search(rows, "A", [2, 1, 2]) == [7, 8, 0, 7]
    assert search(rows, "A", [3]) == []
    assert search(rows, "B", [1, 1]) == [9, 9]


def regression_sort(sort):
    assert sort([(1, 2), (1, 1)]) == [(1, 1), (1, 2)]
    assert sort([(1, 2), (0, 8), (1, 1)]) == [(0, 8), (1, 1), (1, 2)]
