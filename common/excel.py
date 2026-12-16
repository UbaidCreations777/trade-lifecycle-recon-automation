"""Writes analyst-ready Excel reports: styled headers, frozen panes, filters,
number formats and traffic-light colouring on priority/status columns.
Output is plain .xlsx so it opens in Excel 2007 and later."""
from datetime import datetime
from pathlib import Path

import pandas as pd
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

HEADER_FILL = PatternFill("solid", fgColor="1F3864")
HEADER_FONT = Font(bold=True, color="FFFFFF")
TRAFFIC = {
    "HIGH": "F8CBAD", "MEDIUM": "FFE699", "LOW": "E2EFDA",
    "BREAK": "F8CBAD", "FAILED": "F8CBAD", "UNEXPLAINED": "F8CBAD", "FN": "F8CBAD", "FP": "F8CBAD",
    "EXPLAINED": "FFE699", "LATE": "FFE699", "PENDING": "FFE699", "INFO": "FFE699",
    "MATCHED": "E2EFDA", "SETTLED": "E2EFDA", "PASS": "E2EFDA", "TP": "E2EFDA", "OK": "E2EFDA",
}
COLOUR_COLUMNS = {"priority", "status", "recon_status", "result", "check", "escalation_level"}


def _format_sheet(ws, df: pd.DataFrame):
    for cell in ws[1]:
        cell.fill, cell.font = HEADER_FILL, HEADER_FONT
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    ws.freeze_panes = "A2"
    if len(df):
        ws.auto_filter.ref = ws.dimensions

    for idx, col in enumerate(df.columns, start=1):
        letter = get_column_letter(idx)
        sample = df[col].astype(str).head(200)
        width = max([len(str(col))] + [len(s) for s in sample]) + 2
        ws.column_dimensions[letter].width = min(max(width, 10), 60)

        series = df[col]
        fmt = None
        if pd.api.types.is_datetime64_any_dtype(series):
            fmt = "yyyy-mm-dd"
        elif pd.api.types.is_float_dtype(series):
            fmt = "#,##0.00"
        elif pd.api.types.is_integer_dtype(series):
            fmt = "#,##0"
        if fmt:
            for row in ws.iter_rows(min_row=2, min_col=idx, max_col=idx):
                row[0].number_format = fmt

        if str(col).lower() in COLOUR_COLUMNS:
            for row in ws.iter_rows(min_row=2, min_col=idx, max_col=idx):
                c = row[0]
                key = str(c.value).upper().split(" ")[0].split(":")[0] if c.value is not None else ""
                for word, colour in TRAFFIC.items():
                    if key.startswith(word):
                        c.fill = PatternFill("solid", fgColor=colour)
                        break


def save_report(path: Path, sheets: dict) -> Path:
    """Save {sheet_name: DataFrame}. If the file is open in Excel, save a
    timestamped copy instead of crashing."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        return _write(path, sheets)
    except PermissionError:
        alt = path.with_name(f"{path.stem}_{datetime.now():%H%M%S}{path.suffix}")
        print(f"  ! {path.name} is open in Excel - saved as {alt.name}")
        return _write(alt, sheets)


def _write(path: Path, sheets: dict) -> Path:
    with pd.ExcelWriter(path, engine="openpyxl") as xw:
        for name, df in sheets.items():
            sheet = name[:31]
            df.to_excel(xw, sheet_name=sheet, index=False)
            _format_sheet(xw.sheets[sheet], df)
    return path
