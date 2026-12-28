"""First approved set of mock model responses."""


def search(rows, owner, keys):
    requested = set(keys)
    index = {}
    for user, code, value in rows:
        if user == owner and code in requested:
            index.setdefault(code, []).append(value)
    return [value for key in keys for value in index.get(key, ())]


def report(rows, owner):
    credits = debits = 0
    for user, amount in rows:
        if user == owner:
            if amount >= 0:
                credits += amount
            else:
                debits += amount
    return credits, debits


def sort(tasks):
    # Contract: smaller priorities first, then ascending arrival number.
    return sorted(tasks, key=lambda task: (task[0], task[1]))


def regression_search(search):
    rows = [("A", 1, 8), ("B", 1, 9), ("A", 2, 7)]
    assert search(rows, "A", [2, 1, 2]) == [7, 8, 7]
    assert search(rows, "A", [3]) == []


def regression_sort(sort):
    assert sort([(1, 2), (1, 1)]) == [(1, 1), (1, 2)]
