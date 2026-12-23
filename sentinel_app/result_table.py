"""The list of rows from several clients, each led by its client: Query clients' results, and one query of a hunt."""
from . import client_query as fleet
from . import query_runner
from . import ui_kit as kit
from .desktop_theme import px
from .rule_builder_page import column_widths

WIDTH_ROWS = 60  # Rows measured for the starting column widths.


def combined(outcomes, cells, least):
    """(headings, rows, total) to list: about ``cells`` cells at most, so a big answer doesn't freeze the window, but
    never fewer than ``least`` rows. Every client gets a share."""
    names, headings = fleet.combine(outcomes)
    counts = [len(result["rows"]) for result in outcomes]
    rows = []
    for result, count in zip(outcomes, fleet.shares(counts, max(least, cells // (len(names) + 1)))):
        rows += [[result["client"]["target"]] + [query_runner.cell(value) for value in row]
                 for row in fleet.aligned(dict(result, rows=result["rows"][:count]), names)]
    return headings, rows, sum(counts)


def build(parent, headings, rows):
    """(frame, tree, empty message) of a new list for these columns: every query has its own."""
    columns = [("client", "Client", 150, False)] + [(f"c{index}", name, 120, index == len(headings) - 1)
                                                     for index, name in enumerate(headings)]
    frame, tree, empty = kit.table(parent, columns, height=4, icon="search", sort=True, selectmode="extended")
    empty.line.configure(width=px(240))  # Clear of the borders in the narrowest window.
    if headings:
        names = ["Client"] + headings
        for (key, *_), width in zip(columns, column_widths(tree, names, rows[::max(1, len(rows) // WIDTH_ROWS)])):
            tree.column(key, width=width)
    for values in rows: tree.insert("", "end", values=values)
    if rows: empty.hide()
    return frame, tree, empty
