from typing import Protocol
from uuid import UUID

from src.application.grounding_models import MaterialSet
from src.application.series_models import SeriesPlan, SeriesSummary, SeriesView


class SeriesService(Protocol):
    async def submit_series(self, series_id: UUID, editor_id: int, plan: SeriesPlan) -> SeriesView: ...
    async def get_series(self, editor_id: int, series_id: UUID) -> SeriesView | None: ...
    async def list_series(self, editor_id: int, limit: int = 10) -> list[SeriesSummary]: ...
    async def resume_series(
        self, editor_id: int, series_id: UUID, expected_number: int, expected_attempt: int,
    ) -> SeriesView | None: ...
    async def update_series_materials(
        self,
        editor_id: int,
        series_id: UUID,
        expected_number: int,
        expected_attempt: int,
        materials: MaterialSet,
    ) -> SeriesView | None: ...
