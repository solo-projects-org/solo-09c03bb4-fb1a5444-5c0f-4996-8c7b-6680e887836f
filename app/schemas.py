"""请求模型：读数一律为严格非负整数（整立方米）。"""

from datetime import date
from typing import Annotated, Dict

from pydantic import BaseModel, Field

# strict=True：拒绝 12.5、true 等非整数值；ge=0：读数不得为负
ReadingValue = Annotated[int, Field(strict=True, ge=0)]


class DaySubmission(BaseModel):
    """提交一天的完整抄表数：必须恰好覆盖全部水表。"""

    archive_date: date
    readings: Dict[str, ReadingValue]


class CorrectionSubmission(BaseModel):
    """按档号勘误：只列要改的读数，未列出的沿用原值。"""

    readings: Dict[str, ReadingValue]
