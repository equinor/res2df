"""Read summary files into a pandas frame.

A "keyword index" is the index of a keyword in the ``KEYWORDS`` array of the
summary spec, which is also the index of its value in the ``PARAMS`` array of
each step in the summary data file. For an ``ESMRY`` file (written by OPM
flow) it is the index of the key in ``KEYCHECK``, which is also the number of
the ``V<n>`` vector holding its values.

If the case is given without the suffix of a summary file (or with ``.DATA``)
and has an ``ESMRY`` file, that is read in preference to the ``SMSPEC`` and
``UNSMRY`` files, as only the requested vectors need be read. A case given
with a suffix such as ``.SMSPEC`` or ``.UNSMRY`` reads only those files, and
with ``.ESMRY`` only the ``ESMRY`` file, so a stale file of the other format
can be avoided by giving the suffix. The cases it was restarted from are
read in the same format, otherwise they are found without a suffix.

``ESMRY`` keys have the full well and group names while ``SMSPEC`` keys have
them cut to 8 characters. When a case and the case it restarts from are not
of the same format, the keys are matched with the names cut to 8 characters.
If different keys are cut to the same key, none of them are matched, and the
column gets the default value (-99) for the rows of the restart case.
"""

import fnmatch
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import cached_property
from itertools import pairwise
from pathlib import Path
from typing import Any, Protocol, Self

import numpy as np
import numpy.typing as npt
import pandas as pd
from natsort import natsorted
from resfo_utilities import (
    EsmryReader,
    InvalidSummaryError,
    InvalidSummaryKeyError,
    SummaryKeyType,
    SummaryKeyword,
    SummaryReader,
    is_rate,
    make_summary_key,
)

_EPOCH = datetime(1970, 1, 1)
_DEFAULT_VALUE = -99.0
_SECONDS_PER_UNIT = {"DAYS": 24 * 3600, "HOURS": 3600}
_SENTINEL_NAME = ":+:+:+:+"
# resdata ignores the NUMS of YEARS and always reports this get_num
_YEARS_NUMS = -32676
# Snnnn and Annnn are the unformatted and formatted split (non-unified) files
_SMSPEC_SUFFIX = re.compile(
    r"\.(unsmry|funsmry|smspec|fsmspec|[sa]\d{4})", re.IGNORECASE
)
_ESMRY_SUFFIX = re.compile(r"\.esmry", re.IGNORECASE)
_DATA_SUFFIX = re.compile(r"\.data", re.IGNORECASE)
_CHUNK_BYTES = 64 * 1024 * 1024
_WELL = SummaryKeyType.WELL
_GROUP = SummaryKeyType.GROUP
_TOTAL_ROOTS = (
    "OPT", "OIT", "OVPT", "OVIT", "OMT", "GPT", "GIT", "GVPT", "GVIT", "GMT",
    "WGPT", "WGIT", "WPT", "WIT", "WVPT", "WVIT", "WMT", "LPT", "VPT", "VIT",
    "RGT", "EGT", "EXGT", "SGT", "GST", "FGT", "GIMT", "GCT", "NPT", "NIT",
    "CPT", "CIT", "SIT", "SPT", "TIT", "TPT", "GMIT",
)  # fmt: skip
_SEGMENT_TOTAL_ROOTS = ("OFT", "GFT", "WFT")
# Well completion vectors, such as WOPRL. Flow gives these the keyword
# WOPRL__1 in the SMSPEC but the key WOPRL:<well>:1 in the ESMRY.
_WELL_COMPLETION_VARIABLE = re.compile(r"W[OGWLV][PIGOLCF][RT]L")
_LGR_TYPES = {
    SummaryKeyType.LOCAL_WELL,
    SummaryKeyType.LOCAL_BLOCK,
    SummaryKeyType.LOCAL_COMPLETION,
}
_WGNAME_TYPES = {
    SummaryKeyType.WELL,
    SummaryKeyType.GROUP,
    SummaryKeyType.COMPLETION,
    SummaryKeyType.SEGMENT,
    SummaryKeyType.LOCAL_WELL,
    SummaryKeyType.LOCAL_COMPLETION,
    SummaryKeyType.NETWORK,
}


def summary_pandas_frame(
    case: str | os.PathLike[str],
    time_index: str | date | Sequence[datetime | date] | None = None,
    column_keys: Sequence[str] | None = None,
    include_restart: bool = True,
    start_date: str | date | None = None,
    end_date: str | date | None = None,
) -> pd.DataFrame:
    """Create a pandas frame with summary data.

    One row for each time point (including ministeps), or the values
    interpolated to ``time_index`` if given. Rates are given as step functions
    (0 outside the simulated range) while other values are linearly
    interpolated (and constant outside the simulated range).

    The metadata (see :func:`res2df.summary.smry_meta`) for the
    columns is available as ``dframe.attrs["meta"]``.

    Args:
        case: The name of a summary case. The case can be the basename
            (``path/to/CASE``), a summary file (``path/to/CASE.UNSMRY``).
        time_index: Times to interpolate to, or a resampling frequency
            as accepted by :func:`res2df.summary.resample_smry_dates`.
            Default is the times in the summary.
        column_keys: List of key patterns (wildcards ``*`` etc. allowed),
            default is all summary vectors.
        include_restart: Whether to include data from the case it was restarted
            from.
        start_date: Passed on to :func:`res2df.summary.resample_smry_dates`
            when ``time_index`` is a string.
        end_date: Passed on to :func:`res2df.summary.resample_smry_dates`
            when ``time_index`` is a string.

    Raises:
        FileNotFoundError: If no summary files were found for the given case.
        InvalidSummaryError: If the summary files have invalid contents.
    """
    cases = _read_restart_chain(case, include_restart)
    main = cases[0]
    chosen = _select_columns(main, column_keys)
    columns = [name for name, _ in chosen]
    selected = [i for _, i in chosen]
    rates = np.array(
        [is_rate(main.variable(i)) for i in selected],
        dtype=bool,
    )
    times, values = _merge([_read_block(c, chosen, main) for c in cases], len(selected))
    index: pd.Index
    if time_index is None:
        index = _seconds_index(times)
    elif isinstance(time_index, str) and time_index == "raw":
        times, values = _crop(times, values, rates, start_date, end_date)
        index = _seconds_index(times)
    else:
        index, requested = _requested(times, time_index, start_date, end_date)
        values = _interpolate(times, values, rates, requested)
    dframe = pd.DataFrame(index=index, columns=columns, data=values, copy=False)
    dframe.attrs["meta"] = {name: main.meta(i) for name, i in chosen if name != "TIME"}
    return dframe


def _seconds_index(times: npt.NDArray[np.int64]) -> pd.DatetimeIndex:
    return pd.DatetimeIndex(times.astype("datetime64[s]")).as_unit("us")


def _requested(
    times: npt.NDArray[np.int64],
    time_index: str | date | Sequence[datetime | date],
    start_date: str | date | None,
    end_date: str | date | None,
) -> tuple[pd.Index, npt.NDArray[np.int64]]:
    """The index of the frame and the corresponding seconds to interpolate to."""
    index_values: Sequence[datetime | date]
    if isinstance(time_index, (str, date)):
        # Imported here as summary imports this module
        from .summary import resample_smry_dates  # noqa: PLC0415

        if len(times) == 0:
            return pd.Index([]), np.zeros(0, dtype=np.int64)
        # Resampling only depends on the first and last time
        index_values = resample_smry_dates(
            [_to_datetime(times.min()), _to_datetime(times.max())],
            time_index,  # type: ignore[arg-type]
            True,
            start_date,
            end_date,
        )
    else:
        index_values = list(time_index)
    requested = np.array([_naive_seconds(t) for t in index_values], dtype=np.int64)
    if index_values and all(
        isinstance(t, datetime) and t.tzinfo is None for t in index_values
    ):
        # pandas 2 would infer nanoseconds, which overflows after year 2262
        return pd.DatetimeIndex(
            np.array(index_values, dtype="datetime64[us]")
        ), requested
    return pd.Index(index_values), requested


def _crop(
    times: npt.NDArray[np.int64],
    values: npt.NDArray[np.float64],
    rates: npt.NDArray[np.bool_],
    start_date: str | date | None,
    end_date: str | date | None,
) -> tuple[npt.NDArray[np.int64], npt.NDArray[np.float64]]:
    """The times and values at resample_smry_dates(dates, "raw", ...).

    Equivalent to interpolating to those times, but the rows within the range
    are taken as is, and only the rows at start_date and end_date are
    interpolated.
    """
    from .summary import _ensure_date_or_none  # noqa: PLC0415

    if not np.all(times[1:] >= times[:-1]):
        order = np.argsort(times, kind="stable")
        times, values = times[order], values[order]
    start = _ensure_date_or_none(start_date)
    end = _ensure_date_or_none(end_date)
    if not start and not end:
        return times, values
    first, last = 0, len(times)
    head: list[int] = []
    tail: list[int] = []
    if start:
        head = [_naive_seconds(start)]
        first = int(np.searchsorted(times, head[0], "right"))
    if end:
        tail = [_naive_seconds(end)]
        last = int(np.searchsorted(times, tail[0], "left"))
    if head and tail and head[0] >= tail[0]:
        head = []  # The start is also cropped by the end
    edge_times = np.array(head + tail, dtype=np.int64)
    edge_values = _interpolate(times, values, rates, edge_times)
    inside = slice(first, max(first, last))
    return (
        np.concatenate(
            (edge_times[: len(head)], times[inside], edge_times[len(head) :])
        ),
        np.concatenate(
            (edge_values[: len(head)], values[inside], edge_values[len(head) :])
        ),
    )


def _to_datetime(seconds: np.int64) -> datetime:
    return _EPOCH + timedelta(seconds=int(seconds))


def _meta(kw: SummaryKeyword) -> dict[str, Any]:
    """Metadata for a summary vector, as given by resdata.summary.Summary"""
    variable = kw.summary_variable
    key_type = SummaryKeyType.from_variable(variable)
    meta: dict[str, Any] = {
        "unit": kw.unit,
        "is_total": _is_total(variable, key_type),
        "is_rate": is_rate(variable),
        "is_historical": variable.endswith("H")
        and key_type in (_WELL, _GROUP, SummaryKeyType.FIELD),
        "keyword": variable,
        "wgname": kw.name
        if key_type in _WGNAME_TYPES and kw.name and kw.name != _SENTINEL_NAME
        else None,
    }
    if variable == "YEARS":
        meta["get_num"] = _YEARS_NUMS
    elif key_type in _LGR_TYPES:
        meta["get_num"] = 0  # resdata does not use NUMS for LGR variables
    elif kw.number is not None:
        meta["get_num"] = int(kw.number)
    return meta


def _esmry_wgname(key_type: SummaryKeyType, qualifiers: list[str]) -> str:
    """The well or group name of an ESMRY key, split on ``:`` into qualifiers.

    The name itself can contain ``:``. It is what is between the lgr name (for
    local keys) and the trailing connection or segment (for completion and
    segment keys).
    """
    if key_type in (SummaryKeyType.LOCAL_WELL, SummaryKeyType.LOCAL_COMPLETION):
        # Local keys are assumed to be LWOPR:<lgr>:<well> as in resdata. This
        # is untested against flow output as flow does not support LGR.
        qualifiers = qualifiers[1:]
    has_trailing_part = key_type in (
        SummaryKeyType.COMPLETION,
        SummaryKeyType.LOCAL_COMPLETION,
        SummaryKeyType.SEGMENT,
    )
    if has_trailing_part and len(qualifiers) > 1:
        qualifiers = qualifiers[:-1]
    return ":".join(qualifiers)


def _denormalize_key(key: str) -> str:
    """The key of an ESMRY vector as it is in the SMSPEC.

    The completion number of well completion vectors (WOPRL:WELL:1) is part of
    the variable in the SMSPEC (WOPRL__1:WELL), padded with ``_`` to 3 digits
    as flow does.
    """
    variable, *qualifiers = key.split(":")
    if (
        len(qualifiers) > 1
        and qualifiers[-1].isdecimal()
        and _WELL_COMPLETION_VARIABLE.fullmatch(variable)
    ):
        return ":".join([variable + qualifiers[-1].rjust(3, "_"), *qualifiers[:-1]])
    return key


def _is_total(variable: str, key_type: SummaryKeyType) -> bool:
    match key_type:
        case (
            SummaryKeyType.WELL
            | SummaryKeyType.GROUP
            | SummaryKeyType.FIELD
            | SummaryKeyType.REGION
            | SummaryKeyType.COMPLETION
        ):
            return variable[1:].startswith(_TOTAL_ROOTS)
        case SummaryKeyType.LOCAL_WELL | SummaryKeyType.LOCAL_COMPLETION:
            return variable[2:].startswith(_TOTAL_ROOTS)
        case SummaryKeyType.SEGMENT:
            return variable[1:].startswith(_SEGMENT_TOTAL_ROOTS)
        case SummaryKeyType.INTER_REGION:
            return variable[2:4] == "FT" or variable[3:5] == "FT"
        case _:
            return False


def summary_meta(case: str | os.PathLike[str]) -> dict[str, dict[str, Any]]:
    """Metadata for all the summary vectors of the case.

    See :func:`res2df.summary.smry_meta` for the content.
    """
    main = _open_keyed_reader(case)
    return {key: main.meta(i) for key, i in main.by_key.items() if key != "TIME"}


def _naive_seconds(time: datetime | date) -> int:
    """Seconds since epoch, ignoring fractions of seconds and time zone."""
    naive = datetime(
        time.year,
        time.month,
        time.day,
        getattr(time, "hour", 0),
        getattr(time, "minute", 0),
        getattr(time, "second", 0),
    )
    return (naive - _EPOCH) // timedelta(seconds=1)


class _KeyedReader(Protocol):
    """A summary case, with its keys identified by their keyword index."""

    @property
    def restart(self) -> str | None: ...

    @property
    def keys(self) -> list[str | None]: ...

    @property
    def by_key(self) -> dict[str, int]: ...

    @property
    def truncated_by_key(self) -> dict[str, int]: ...

    def variable(self, index: int) -> str: ...

    def meta(self, index: int) -> dict[str, Any]: ...

    def read_values(
        self, keyword_indices: list[int]
    ) -> tuple[npt.NDArray[np.int64], npt.NDArray[np.float64]]: ...


@dataclass(frozen=True)
class _KeyedEsmry:
    """The layout of an ESMRY file, and the reader.

    Attributes:
        reader: Reader for the ESMRY file of the case.
        key_names: The summary key at each keyword index, as in the ESMRY file.
        units: The unit at each keyword index.
        time_keyword_index: The keyword index of TIME.
        time_unit: The number of seconds per unit of TIME.
        restart: Path of the case this case was restarted from.
        by_key: The last keyword index for each key.
    """

    reader: EsmryReader
    key_names: list[str]
    units: list[str]
    time_keyword_index: int
    time_unit: int
    restart: str | None

    @cached_property
    def _smspec_keys(self) -> list[str]:
        """The key at each keyword index, named as in the SMSPEC."""
        return [_denormalize_key(key) for key in self.key_names]

    @property
    def keys(self) -> list[str | None]:
        return list(self._smspec_keys)

    @cached_property
    def by_key(self) -> dict[str, int]:
        return {key: i for i, key in enumerate(self._smspec_keys)}

    @cached_property
    def truncated_by_key(self) -> dict[str, int]:
        """The last keyword index for each key with names cut to 8 characters.

        Different keys that are cut to the same key are ambiguous, and are
        left out.
        """
        full_keys: dict[str, set[str]] = {}
        for key in self.by_key:
            full_keys.setdefault(_truncate_key(key), set()).add(key)
        return {
            cut: self.by_key[next(iter(keys))]
            for cut, keys in full_keys.items()
            if len(keys) == 1
        }

    def variable(self, index: int) -> str:
        return self._smspec_keys[index].split(":")[0]

    def meta(self, index: int) -> dict[str, Any]:
        """Metadata derived from the key as the ESMRY file has no summary spec.

        The ``get_num`` of block and completion vectors depends on the grid
        dimensions which are not in the ESMRY file, so they get 0, as do
        field, well and group vectors (which is what flow writes to NUMS).
        """
        variable, *qualifiers = self._smspec_keys[index].split(":")
        key_type = SummaryKeyType.from_variable(variable)
        meta: dict[str, Any] = {
            # flow leaves the unit of YEARS blank in the ESMRY file
            "unit": "YEARS" if variable == "YEARS" else self.units[index],
            "is_total": _is_total(variable, key_type),
            "is_rate": is_rate(variable),
            "is_historical": variable.endswith("H")
            and key_type in (_WELL, _GROUP, SummaryKeyType.FIELD),
            "keyword": variable,
            "wgname": None,
            "get_num": _YEARS_NUMS if variable == "YEARS" else 0,
        }
        if key_type in _WGNAME_TYPES and qualifiers:
            meta["wgname"] = _esmry_wgname(key_type, qualifiers)
        if key_type in (
            SummaryKeyType.REGION,
            SummaryKeyType.AQUIFER,
            SummaryKeyType.SEGMENT,
        ):
            if qualifiers and qualifiers[-1].isdecimal():
                meta["get_num"] = int(qualifiers[-1])
        elif _WELL_COMPLETION_VARIABLE.fullmatch(variable[:5]):
            completion = variable[5:].lstrip("_")
            if completion.isdecimal():
                meta["get_num"] = int(completion)
        elif key_type is SummaryKeyType.INTER_REGION:
            regions = qualifiers and re.fullmatch(r"(\d+)-(-?\d+)", qualifiers[0])
            if regions:
                meta["get_num"] = int(regions[1]) + 32768 * (int(regions[2]) + 10)
        return meta

    def read_values(
        self, keyword_indices: list[int]
    ) -> tuple[npt.NDArray[np.int64], npt.NDArray[np.float64]]:
        """The time (in seconds since epoch) and values for each step."""
        columns = [self.time_keyword_index, *keyword_indices]
        # The same key may be selected for several columns
        positions: dict[int, list[int]] = {}
        for position, index in enumerate(columns):
            positions.setdefault(index, []).append(position)
        wanted = sorted(positions)
        # The vectors are given in the order of the file. Each is written to
        # its rows of a (columns, steps) matrix as it is read, so the vectors
        # are not kept. As the values are float32 in the file, the matrix is
        # too, and is cast in _to_seconds. The transposed matrix is Fortran
        # ordered, which is also how pandas stores the frame, so the cast is
        # the only copy.
        data: npt.NDArray[np.float32] | None = None
        vectors = self.reader.values(
            report_step_only=False,
            keys=[self.key_names[i] for i in wanted],
        )
        for index, vector in zip(wanted, vectors, strict=True):
            if data is None:
                data = np.empty((len(columns), len(vector)), dtype=np.float32)
            for position in positions[index]:
                data[position] = vector
        if data is None:
            data = np.empty((len(columns), 0), dtype=np.float32)
        return _to_seconds(self.reader.start_date, self.time_unit, data.T)

    @classmethod
    def read(cls, reader: EsmryReader) -> Self:
        keys = reader.summary_keys
        time_keyword_indices = [i for i, key in enumerate(keys) if key == "TIME"]
        if not time_keyword_indices:
            raise InvalidSummaryError("KEYCHECK did not contain TIME in summary")
        # See _KeyedSmry.read for why the last TIME is used
        time_keyword_index = time_keyword_indices[-1]
        unit = reader.units[time_keyword_index]
        if unit not in _SECONDS_PER_UNIT:
            raise InvalidSummaryError(f"Unknown date unit in summary: {unit}")
        return cls(
            reader,
            keys,
            reader.units,
            time_keyword_index,
            _SECONDS_PER_UNIT[unit],
            reader.restart,
        )


@dataclass(frozen=True)
class _KeyedSmry:
    """The layout of one summary (its keys) and the reader.

    Attributes:
        reader: Reader for the summary files of the case.
        keywords: The keyword (variable, name, number, ...) at each keyword index.
        dimensions: The first two values of DIMENS in the summary spec.
        time_keyword_index: The keyword index of TIME.
        time_unit: The number of seconds per unit of TIME.
        restart: Path of the case this case was restarted from.
        keys: The summary key at each keyword index, None if invalid.
        by_key: The last keyword index for each key.
    """

    reader: SummaryReader
    keywords: tuple[SummaryKeyword, ...]
    dimensions: tuple[int, int]
    time_keyword_index: int
    time_unit: int
    restart: str | None

    @cached_property
    def keys(self) -> list[str | None]:
        keys: list[str | None] = []
        key_types: dict[str, SummaryKeyType] = {}
        for kw in self.keywords:
            variable = kw.summary_variable
            key_type = key_types.get(variable)
            if key_type is None:
                key_type = key_types[variable] = SummaryKeyType.from_variable(variable)
            # Most keyword indices are typically unused well/group slots, which
            # are skipped up front as raising for each of them is expensive
            if (key_type is _WELL or key_type is _GROUP) and (
                not kw.name or kw.name == _SENTINEL_NAME
            ):
                keys.append(None)
                continue
            try:
                keys.append(
                    make_summary_key(
                        variable,
                        kw.number,
                        kw.name,
                        self.dimensions[0],
                        self.dimensions[1],
                        kw.lgr_name,
                        kw.li,
                        kw.lj,
                        kw.lk,
                    )
                )
            except InvalidSummaryKeyError:
                keys.append(None)
        return keys

    @cached_property
    def by_key(self) -> dict[str, int]:
        return {key: i for i, key in enumerate(self.keys) if key is not None}

    @property
    def truncated_by_key(self) -> dict[str, int]:
        # The names in the SMSPEC are already cut to 8 characters
        return self.by_key

    def variable(self, index: int) -> str:
        return self.keywords[index].summary_variable

    def meta(self, index: int) -> dict[str, Any]:
        return _meta(self.keywords[index])

    def read_values(
        self, keyword_indices: list[int]
    ) -> tuple[npt.NDArray[np.int64], npt.NDArray[np.float64]]:
        """The time (in seconds since epoch) and values for each step."""
        columns = np.array([self.time_keyword_index, *keyword_indices], dtype=np.intp)
        data = np.empty((256, len(columns)), dtype=np.float32)
        steps = 0
        for row in self.reader.values(report_step_only=False):
            if len(row) != len(self.keywords):
                raise InvalidSummaryError(
                    f"Expected {len(self.keywords)} values in each step, got {len(row)}"
                )
            if steps == len(data):
                data = np.resize(data, (2 * steps, len(columns)))
            data[steps] = row[columns]
            steps += 1
        return _to_seconds(self.reader.start_date, self.time_unit, data[:steps])

    @classmethod
    def read(cls, reader: SummaryReader) -> Self:
        dims = reader.dimensions
        if dims is None:
            raise InvalidSummaryError("Keyword DIMENS missing in summary spec")
        keywords = tuple(reader.summary_keywords)

        time_keyword_indices = [
            i for i, kw in enumerate(keywords) if kw.summary_variable == "TIME"
        ]
        if not time_keyword_indices:
            raise InvalidSummaryError("KEYWORDS did not contain TIME in summary spec")
        # There should only be one time index, and likely the first one (0)
        # and that is the one we expect to use, but we ensure backwards compatability
        # with resdata by selecting the last one
        time_keyword_index = time_keyword_indices[-1]
        unit = keywords[time_keyword_index].unit
        if unit not in _SECONDS_PER_UNIT:
            raise InvalidSummaryError(f"Unknown date unit in summary spec: {unit}")

        return cls(
            reader,
            keywords,
            (dims[0], dims[1]),
            time_keyword_index,
            _SECONDS_PER_UNIT[unit],
            reader.restart,
        )


def _truncate_key(key: str) -> str:
    """The key with the well or group name cut to 8 characters, as in SMSPEC."""
    variable, *qualifiers = key.split(":")
    key_type = SummaryKeyType.from_variable(variable)
    if key_type not in _WGNAME_TYPES or not qualifiers:
        return key
    is_local = key_type in (
        SummaryKeyType.LOCAL_WELL,
        SummaryKeyType.LOCAL_COMPLETION,
    )
    leading = qualifiers[:1] if is_local else []
    name = _esmry_wgname(key_type, qualifiers)
    trailing = qualifiers[len(leading) + len(name.split(":")) :]
    return ":".join([variable, *leading, name[:8], *trailing])


def _read_block(
    case: _KeyedReader,
    chosen: list[tuple[str, int]],
    main: _KeyedReader,
) -> tuple[npt.NDArray[np.int64], npt.NDArray[np.float64]]:
    """The times and values for the chosen columns, found by key in the case.

    Only the needed keyword indices are kept while reading. Columns
    not present in the case gets the default value.

    If the case is not of the same format (ESMRY or SMSPEC) as the main
    case, the keys are compared with well and group names cut to 8 characters.
    Keys that are ambiguous when cut get the default value.
    """
    if type(case) is type(main):
        source = [case.by_key.get(name) for name, _ in chosen]
    else:
        cut = [_truncate_key(name) for name, _ in chosen]
        source = [
            case.truncated_by_key.get(c) if c in main.truncated_by_key else None
            for c in cut
        ]
    found = [i for i, src in enumerate(source) if src is not None]
    times, values = case.read_values([src for src in source if src is not None])
    if len(found) == len(chosen):
        return times, values
    block = np.full((len(times), len(chosen)), _DEFAULT_VALUE)
    block[:, found] = values
    return times, block


def _to_seconds(
    start_date: datetime, time_unit: int, data: npt.NDArray[np.float32 | np.float64]
) -> tuple[npt.NDArray[np.int64], npt.NDArray[np.float64]]:
    """Split data with TIME as first column into seconds since epoch and values."""
    # resdata ignores the time of day in STARTDAT
    # one can avoid this by dropping .date()
    # kept for backwards compatability
    start_time = _naive_seconds(start_date.date())
    times = np.trunc(start_time + data[:, 0].astype(np.float64) * time_unit)
    return times.astype(np.int64), data[:, 1:].astype(np.float64, copy=False)


def _merge(
    blocks: list[tuple[npt.NDArray[np.int64], npt.NDArray[np.float64]]], width: int
) -> tuple[npt.NDArray[np.int64], npt.NDArray[np.float64]]:
    """Merge the times and values of the cases (the first being the main case).

    The cases are ordered by their start, and each case is cut
    where the next one starts.
    """

    # When the main case and a restart ancestor share their first timestamp,
    # the following cutoff discards all the main cases rows. For example, main
    # times [0, 10, 20] and parent times [0, 10] produce only the parent's
    # data, losing the main-case timestep. This is a known quirk, and is kept
    # like this for backwards compatability with resdata.Summary.pandas_frame

    ordered = sorted((b for b in blocks if len(b[0]) > 0), key=lambda b: b[0][0])
    if not ordered:
        return np.zeros(0, dtype=np.int64), np.zeros((0, width))
    ends = [
        int(np.searchsorted(times, next_times[0], "left"))
        for (times, _), (next_times, _) in pairwise(ordered)
    ] + [len(ordered[-1][0])]
    parts = [
        (times[:end], values[:end])
        for (times, values), end in zip(ordered, ends, strict=True)
    ]
    if len(parts) == 1:
        return parts[0]  # Avoid creating a copy with np.concatenate
    return np.concatenate([t for t, _ in parts]), np.concatenate([v for _, v in parts])


def _read_restart_chain(
    case_path: str | os.PathLike[str], include_restart: bool
) -> list[_KeyedReader]:
    files: list[_KeyedReader] = []
    visited: set[Path] = set()
    # As in resdata, the restart cases are read in the format asked for
    file_format = _format_of(case_path)
    current: str | os.PathLike[str] | None = case_path
    while current and Path(current).resolve() not in visited:
        try:
            case = _open_keyed_reader(current, file_format)
        except FileNotFoundError:
            if not files:  # No files found
                raise
            else:
                break  # Did not find a restart
        files.append(case)
        visited.add(Path(current).resolve())
        current = case.restart if include_restart else None
    return files


def _format_of(case_path: str | os.PathLike[str]) -> str | None:
    """ "smspec" or "esmry" if the suffix of the case gives the format."""
    suffix = Path(case_path).suffix
    if _SMSPEC_SUFFIX.fullmatch(suffix):
        return "smspec"
    if _ESMRY_SUFFIX.fullmatch(suffix):
        return "esmry"
    return None


def _open_keyed_reader(
    case_path: str | os.PathLike[str], file_format: str | None = None
) -> _KeyedReader:
    """The summary files of the case, in the format given by the suffix.

    With the suffix of a SMSPEC or UNSMRY file only those are read, and with
    the suffix of an ESMRY file only that is read, so a stale file of the
    other format is ignored. Otherwise (no suffix, or .DATA) the ESMRY file is
    read if it exists, and the SMSPEC and UNSMRY files if not.

    The ``file_format`` ("smspec" or "esmry") is used instead of the one given
    by the suffix, which is how the restart cases get the format of the case.
    """
    path = Path(case_path)
    file_format = file_format or _format_of(path)
    esmry_path = path
    if _DATA_SUFFIX.fullmatch(path.suffix):
        esmry_path = path.with_suffix("")
        # Without the explicit suffix EsmryReader takes CASE.esmry as the file
        if _ESMRY_SUFFIX.fullmatch(esmry_path.suffix):
            esmry_path = esmry_path.with_name(esmry_path.name + ".ESMRY")
    if file_format == "smspec":
        return _KeyedSmry.read(SummaryReader(case_path=case_path))
    if file_format == "esmry":
        return _KeyedEsmry.read(EsmryReader(case_path=esmry_path))
    try:
        esmry = EsmryReader(case_path=esmry_path)
    except FileNotFoundError:
        return _KeyedSmry.read(SummaryReader(case_path=case_path))
    return _KeyedEsmry.read(esmry)


def _select_columns(
    first: _KeyedReader, column_keys: Sequence[str] | None
) -> list[tuple[str, int]]:
    """The names and keyword indices of the columns to include in the frame.

    No column keys means all, in the order of the file, otherwise
    each pattern gives the matching keys in natural sorted order.
    The last keyword index with a given key is the one that is used, so
    duplicated keys give several columns with the same values.
    """
    if column_keys is None:
        return [(k, first.by_key[k]) for k in first.keys if k and k != "TIME"]
    if not column_keys:
        return []
    by_pattern = first.by_key
    wildcards = [p for p in column_keys if _is_wildcard(p)]
    # One pass with all patterns combined (as in resdata's view_summary),
    # the per-pattern matching then only visits the candidates.
    candidates: list[str] = []
    if wildcards:
        any_match = re.compile("|".join(map(fnmatch.translate, wildcards))).match
        candidates = [k for k in by_pattern if any_match(k)]
    chosen = []
    for pattern in column_keys:
        if not _is_wildcard(pattern):
            if pattern in by_pattern:
                chosen.append((pattern, by_pattern[pattern]))
            continue
        match = re.compile(fnmatch.translate(pattern)).match
        keys = [k for k in candidates if match(k)]
        if pattern == "*" and "TIME" in by_pattern:
            keys.remove("TIME")
        chosen.extend((key, by_pattern[key]) for key in natsorted(keys))
    return chosen


def _is_wildcard(pattern: str) -> bool:
    return any(c in pattern for c in "*?[")


def _interpolate(
    times: npt.NDArray[np.int64],
    values: npt.NDArray[np.float64],
    rates: npt.NDArray[np.bool_],
    requested: npt.NDArray[np.int64],
) -> npt.NDArray[np.float64]:
    """Evaluate the values at the requested times.

    Rates are step functions, other values are interpolated. Outside the
    simulated range rates are 0 and others are the first/last value.
    """
    if len(times) == 0:
        return np.zeros((len(requested), values.shape[1]))
    # Interpolate in chunks to bound the size of the temporaries
    if values.flags.f_contiguous and not values.flags.c_contiguous:
        # Column-wise storage (as read from ESMRY files): gathering steps from
        # it is very slow, so the transposed matrix is interpolated instead, one
        # chunk of columns at a time. The result is then also column-wise, which
        # is how pandas stores it anyway.
        transposed = values.T
        weights = _interpolation_weights(times, requested)
        result = np.empty((values.shape[1], len(requested)))
        columns = max(1, _CHUNK_BYTES // max(1, len(requested) * values.itemsize))
        for start in range(0, len(transposed), columns):
            chunk = slice(start, start + columns)
            _interpolate_columns_into(
                transposed[chunk], rates[chunk], weights, result[chunk]
            )
        return result.T
    result = np.empty((len(requested), values.shape[1]))
    rows = max(1, _CHUNK_BYTES // max(1, values.shape[1] * values.itemsize))
    for start in range(0, len(requested), rows):
        chunk = slice(start, start + rows)
        weights = _interpolation_weights(times, requested[chunk])
        _interpolate_into(values, rates, weights, result[chunk])
    return result


@dataclass(frozen=True)
class _Weights:
    """Where and how to interpolate for each requested time.

    Attributes:
        lower: The index of the step at or before each requested time.
        upper: The index of the step after each requested time.
        weight_lower: The weight of the value at lower.
        weight_upper: The weight of the value at upper.
        below: Whether each requested time is before the first step.
        above: Whether each requested time is after the last step.
    """

    lower: npt.NDArray[np.intp]
    upper: npt.NDArray[np.intp]
    weight_lower: npt.NDArray[np.float64]
    weight_upper: npt.NDArray[np.float64]
    below: npt.NDArray[np.bool_]
    above: npt.NDArray[np.bool_]


def _interpolation_weights(
    times: npt.NDArray[np.int64], requested: npt.NDArray[np.int64]
) -> _Weights:
    after = np.searchsorted(times, requested, side="left")
    lower = np.maximum(after - 1, 0)
    upper = np.minimum(after, len(times) - 1)
    diff = (times[upper] - times[lower]).astype(np.float64)
    with np.errstate(divide="ignore", invalid="ignore"):
        # Weights computed as in resdata to get the same rounding
        weight_lower = (times[upper] - requested) / diff
        weight_upper = (requested - times[lower]) / diff
    first = after == 0
    weight_lower[first] = 1.0
    weight_upper[first] = 0.0
    return _Weights(
        lower,
        upper,
        weight_lower,
        weight_upper,
        requested < times[0],
        requested > times[-1],
    )


def _interpolate_into(
    values: npt.NDArray[np.float64],
    rates: npt.NDArray[np.bool_],
    weights: _Weights,
    result: npt.NDArray[np.float64],
) -> None:
    """Interpolate row-wise values (one row per step) into result."""
    np.take(values, weights.lower, axis=0, out=result)
    result *= weights.weight_lower[:, None]
    result += values[weights.upper] * weights.weight_upper[:, None]
    if rates.any():
        result[:, rates] = values[weights.upper][:, rates]
    if weights.below.any():
        result[weights.below] = np.where(rates, 0.0, values[0])
    if weights.above.any():
        result[weights.above] = np.where(rates, 0.0, values[-1])


def _interpolate_columns_into(
    transposed: npt.NDArray[np.float64],
    rates: npt.NDArray[np.bool_],
    weights: _Weights,
    result: npt.NDArray[np.float64],
) -> None:
    """Interpolate column-wise values (one row per key) into result."""
    np.take(transposed, weights.lower, axis=1, out=result)
    result *= weights.weight_lower
    upper = transposed[:, weights.upper]
    result += upper * weights.weight_upper
    if rates.any():
        result[rates] = upper[rates]
    if weights.below.any():
        result[:, weights.below] = np.where(rates, 0.0, transposed[:, 0])[:, None]
    if weights.above.any():
        result[:, weights.above] = np.where(rates, 0.0, transposed[:, -1])[:, None]
