"""Synthetic contracts. Each function is a standalone file in the demo Git repo."""


def search(rows, owner, keys):
    result = []
    for key in keys:
        for user, code, value in rows:
            if user == owner and code == key:
                result.append(value)
    return result


def report(rows, owner):
    credits = [amount for user, amount in rows if user == owner and amount >= 0]
    debits = [amount for user, amount in rows if user == owner and amount < 0]
    return sum(credits), sum(debits)


def sort(tasks):
    # Contract: smaller priorities first, then ascending arrival number.
    return sorted(tasks, key=lambda task: (task[0], -task[1]))


def smoke_search(search):
    assert search([("A", 1, 8)], "A", [1]) == [8]
    assert search([], "A", []) == []


def smoke_report(report):
    assert report([("A", 4), ("A", -3)], "A") == (4, -3)
    assert report([], "A") == (0, 0)


def smoke_sort(sort):
    assert sort([(2, 1), (1, 2)]) == [(1, 2), (2, 1)]
    assert sort([]) == []
