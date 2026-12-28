"""Synthetic wrong answers. They must never pass the independent checks."""


def search(rows, owner, keys):
    return []


def report(rows, owner):
    return 0, 0


def sort(tasks):
    return sorted(tasks, reverse=True)


def regression_search(search):
    assert search([("A", 1, 8)], "A", [1, 1]) == [8]


def regression_sort(sort):
    assert sort([(1, 2), (1, 1)]) == [(1, 2), (1, 1)]
