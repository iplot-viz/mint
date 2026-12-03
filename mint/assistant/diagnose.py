"""Why rows of the table aren't drawn, read from MINT itself: answered without the model."""
import difflib
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from mint.assistant.snapshot import RowInfo, Snapshot
from mint.gui.mtErrorCatalog import ErrorCatalog
from mint.models.utils.mtExpressionCheck import X_AS_ROWS, X_AS_Y

# A question about the table's state: "why are they red?", "what is wrong?"...
ABOUT_STATE = re.compile(
    r"\b(?:red|wrong|errors?|fail\w*|broken|problems?|issues?|not (?:work\w*|drawn|shown)|doesn'?t work|nothing|"
    r"empty|blank)\b", re.IGNORECASE)
ASKING = re.compile(r"\?|^\s*(?:why|what|how come)\b", re.IGNORECASE)
INVALID = "Invalid|"
# The Status of a row whose computing failed, then why (see MTSignalsModel._status_of); a count of points alone is
# what MINT said before it said why.
COMPUTING = "Processing|"
POINTS = re.compile(r"\d+ points\b")
# A request to put the data sources right: "fix the data source of the signals"...
FIXING = re.compile(r"\b(?:fix|correct|repair|solve|sort out|change|update|switch|replace)\b", re.IGNORECASE)
SOURCE_WORDS = re.compile(r"\b(?:data ?sources?|sources?|ds)\b", re.IGNORECASE)
THEM = re.compile(r"^\s*(?:please\s+)?(?:fix|correct|change|repair)\w*\s+(?:it|them|that|those|these|this)\b",
                  re.IGNORECASE)
# The whole message asks to put the expressions right, and names no change: "can you correct my expression?".
FIX_EXPRESSION = re.compile(
    r"^\s*(?:(?:can|could|would|will) you\s+)?(?:please\s+)?(?:fix|correct|repair|solve|sort out)\s+"
    r"(?:(?:my|the|this|that|these|those)\s+)?(?:x\s+)?(?:expressions?|formulas?)(?:\s+please)?\s*[?.!]*\s*$",
    re.IGNORECASE)
# The whole message asks to put one row right, by a name only: "can you fix EC-GN-P01-GBF-FHPS:STAT-PREP-WF?", "correct
# the x expression of TT01". Whether the name is a row's is the table's to say.
FIX_ROW = re.compile(
    r"^\s*(?:(?:can|could|would|will) you\s+)?(?:please\s+)?(?:fix|correct|repair|solve|sort out)\s+"
    r"(?:(?:my|the|this|that)\s+)?(?:(?:x\s+)?(?:expressions?|formulas?)\s+(?:of|for|in)\s+(?:the\s+)?)?"
    r"(?:(?:row|signal|variable|plot)\s+)?[\w.:\-]+(?:\s+please)?\s*[?.!]*\s*$", re.IGNORECASE)
# A traceback pasted from the log or a terminal, what the canvas says of an x and a y that don't match, or a line of
# MINT's log: as the terminal shows it ("2026-12-02 11:05:22 - WARNING - ..."), as its file keeps it ("...][ERROR]..."),
# or what it says of a row that failed.
ERROR_PASTED = re.compile(r"Traceback \(most recent call last\)|File \"[^\"]+\", line \d+|"
                          r"X and Y arrays must be the same shape|x and y must have same first dimension|"
                          r"\b\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:[.,]\d+)? - (?:WARNING|ERROR|CRITICAL) - |"
                          r"\]\[(?:WARNING|ERROR|CRITICAL)\]|"
                          r"(?:Processing|Data Access) Error in (?:signal '[^']*', )?variable/expression=")
# Pointing at the row meant, right after MINT told which rows fail: "no, I'm talking about this variable ...". Not
# "what about ...": "what about TT01 in log scale?" asks for something else.
POINTING = re.compile(r"\b(?:talking|speaking|asking) about\b|\bi mean[t]?\b", re.IGNORECASE)
# The Status of a row whose x hasn't as many values as y, or as each row of y with a slider (see
# mtExpressionCheck.misfit), and an x that is a single np.arange(...), which numbers the values of y.
X_MISFIT = re.compile(rf"^The x expression failed: .*; ({re.escape(X_AS_ROWS)}|{re.escape(X_AS_Y)})$")
NUMBERS = re.compile(r"^\s*np\.arange\s*\((.*)\)\s*$")
# What the Status of a row read with fewer samples than there are ends with.
DOWNSAMPLED = "|Downsampled"
# The Status of a row whose data couldn't be read (see StatusInfo), and what MINT says of it.
READ_FAILED = "Data-Access|"
NOTHING_READ = "No data could be read for it in this time range"


@dataclass
class Problems:
    missing: Dict[str, List[RowInfo]] = field(default_factory=dict)  # a data source not here -> the rows using it
    invalid: List[Tuple[RowInfo, str]] = field(default_factory=list)  # other rows that can't be drawn, and why
    sources: List[str] = field(default_factory=list)  # those a row can use here

    def __bool__(self):
        return bool(self.missing or self.invalid)


def find(snap: Snapshot, sources) -> Problems:
    """Rows naming a data source that isn't here, then rows whose Status says they are invalid or couldn't be
    computed, with the reason it gives."""
    problems = Problems(sources=list(sources))
    for row in snap.rows:
        if row.data_source and row.data_source not in problems.sources:
            problems.missing.setdefault(row.data_source, []).append(row)
        elif row.status.startswith(INVALID):
            problems.invalid.append((row, row.status[len(INVALID):].strip()))
        elif row.status.startswith(COMPUTING):
            reason = _computing_reason(row)
            problems.invalid.append((row, "Computing it failed" if POINTS.match(reason) else reason))
    return problems


def _computing_reason(row: RowInfo) -> str:
    reason = row.status[len(COMPUTING):].strip()
    return reason[:-len(DOWNSAMPLED)] if reason.endswith(DOWNSAMPLED) else reason


def named_problems(problems: Problems, snap: Snapshot, named_ids) -> Tuple[Problems, int]:
    """What fails among the rows a message names, and how many other rows fail.

    Rows whose data couldn't be read count too: asked about by name, that is why they aren't drawn."""
    named_ids = set(named_ids)
    focus = Problems(sources=problems.sources)
    for source, rows in problems.missing.items():
        if any(row.id in named_ids for row in rows):
            focus.missing[source] = [row for row in rows if row.id in named_ids]
    focus.invalid = [(row, reason) for row, reason in problems.invalid if row.id in named_ids]
    failing = {row.id for rows in focus.missing.values() for row in rows} | {row.id for row, _ in focus.invalid}
    focus.invalid += [(row, NOTHING_READ) for row in snap.rows
                      if row.id in named_ids and row.id not in failing and row.status.startswith(READ_FAILED)]
    others = sum(len(rows) for rows in problems.missing.values()) + len(problems.invalid) - len(failing)
    return focus, others


def what_to_do(row: RowInfo) -> Optional[dict]:
    """The entry of the error reference (see mint/data/help/errors.json) for what the Status of the row says, if any."""
    try:
        return ErrorCatalog.instance().match(row.status)
    except Exception:
        return None


def points_at(text: str) -> bool:
    """ "No, I'm talking about ...", "what about ...": the message points at the row it names."""
    return bool(POINTING.search(text or ""))


def x_fix(row: RowInfo) -> Optional[str]:
    """For a row whose Status says its x hasn't as many values as y, or as each row of y with a slider, while the x
    only numbers the values of y (a single np.arange), or is empty with a slider: the x that numbers them right. None
    for any other row: another x says something only the user knows, and the time of a PlotXY that doesn't fit its
    y is a problem of the data."""
    if not row.status.startswith(COMPUTING):
        return None
    found = X_MISFIT.match(_computing_reason(row))
    if found is None or not (_numbers_alone(row.x) if row.x.strip() else found.group(1) == X_AS_ROWS):
        return None
    y = row.y.strip() or "${self}.data"
    fix = f"np.arange(np.shape({y})[-1])" if found.group(1) == X_AS_ROWS else f"np.arange(np.size({y}))"
    # The command that applies it quotes it, which would change these.
    return None if '"' in fix or "\\" in fix or fix == row.x.strip() else fix


def _numbers_alone(x: str) -> bool:
    """Whether the x is np.arange(...) and nothing else: in np.arange(n) * 1e-3 the rest says something more."""
    found = NUMBERS.match(x)
    depth = 0
    for char in found.group(1) if found else "":
        depth += {"(": 1, ")": -1}.get(char, 0)
        if depth < 0:  # the call closes before the end
            return False
    return found is not None and depth == 0


def asks_to_fix_expression(text: str) -> bool:
    """A request to put the expressions of the table right, which names no change: "can you correct my expression?"."""
    return bool(FIX_EXPRESSION.match(text or ""))


def asks_to_fix_row(text: str) -> bool:
    """A request to put a row right that only names it: "fix EC-GN-P01-GBF-FHPS:STAT-PREP-WF". Whether the name is a
    row's is the table's to say."""
    return bool(FIX_ROW.match(text or ""))


def pasted_error(text: str) -> bool:
    """An error pasted into the message, as a traceback of the log: what it is about is in the table."""
    return bool(ERROR_PASTED.search(text or ""))


def asks_about_state(text: str) -> bool:
    """A question about what is wrong, red or not drawn, rather than a request to change something."""
    return bool(ABOUT_STATE.search(text or "")) and bool(ASKING.search(text or ""))


def asks_to_fix(text: str, sources, offered: bool = False) -> bool:
    """A request to fix the data sources that names none of them: the change MINT found is the one meant. Right
    after MINT offered it, "fix them" says the same."""
    text = text or ""
    if any(re.search(rf"(?<![\w-]){re.escape(source)}(?![\w-])", text, re.IGNORECASE) for source in sources):
        return False
    return bool(FIXING.search(text) and SOURCE_WORDS.search(text)) or (offered and bool(THEM.search(text)))


def replacement(name: str, sources) -> Optional[str]:
    """The data source here that one no longer here most likely became: imaspy -> imas; the only one there is."""
    sources = list(sources)
    lowered = {source.lower(): source for source in sources}
    prefixed = [s for s in sources if name.lower().startswith(s.lower()) or s.lower().startswith(name.lower())]
    if len(prefixed) == 1:
        return prefixed[0]
    close = difflib.get_close_matches(name.lower(), list(lowered), n=1, cutoff=0.6)
    if close:
        return lowered[close[0]]
    return sources[0] if len(sources) == 1 else None
