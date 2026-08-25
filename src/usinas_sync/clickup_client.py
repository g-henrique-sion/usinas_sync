from __future__ import annotations

import logging
import time

import requests

from .config import Settings


logger = logging.getLogger(__name__)


class ClickUpClient:
    def __init__(self, settings: Settings) -> None:
        self._base_url = settings.clickup_base_url
        self._list_id = settings.clickup_list_id
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Authorization": settings.clickup_token,
                "Content-Type": "application/json",
            }
        )

    def close(self) -> None:
        self._session.close()

    def fetch_tasks(
        self,
        *,
        include_closed: bool = True,
        date_updated_gt: int | None = None,
        list_id: str | None = None,
    ) -> list[dict]:
        tasks_all: list[dict] = []
        page = 0
        page_limit = 100

        while True:
            params: dict[str, str | int] = {
                "page": page,
                "limit": page_limit,
                "include_closed": str(include_closed).lower(),
                "subtasks": "true",
            }
            if date_updated_gt is not None:
                params["date_updated_gt"] = str(date_updated_gt)

            effective_list_id = list_id or self._list_id
            payload = self._get_json(
                f"{self._base_url}/list/{effective_list_id}/task",
                params=params,
            )
            tasks = payload.get("tasks") or []
            if not isinstance(tasks, list):
                raise RuntimeError("Resposta invalida do ClickUp: tasks nao e uma lista.")

            tasks_all.extend(task for task in tasks if isinstance(task, dict))
            last_page = payload.get("last_page")
            if last_page is True or len(tasks) < page_limit:
                break

            page += 1
            time.sleep(0.3)

        return tasks_all

    def set_custom_field_value(
        self,
        task_id: str,
        field_id: str,
        value: object,
        *,
        value_options: dict | None = None,
    ) -> None:
        body: dict[str, object] = {"value": value}
        if value_options:
            body["value_options"] = value_options
        self._request_json(
            "POST",
            f"{self._base_url}/task/{task_id}/field/{field_id}",
            json_body=body,
        )

    def _get_json(self, url: str, *, params: dict) -> dict:
        return self._request_json("GET", url, params=params)

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict | None = None,
        json_body: dict | None = None,
    ) -> dict:
        for attempt in range(1, 5):
            try:
                response = self._session.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    timeout=30,
                )
                if response.status_code == 429:
                    wait_s = min(float(response.headers.get("Retry-After", "30")), 90)
                    logger.warning("ClickUp rate limit; retry em %.0fs.", wait_s)
                    time.sleep(wait_s)
                    continue
                if response.status_code in {500, 502, 503, 504}:
                    wait_s = 2 ** (attempt - 1)
                    logger.warning(
                        "ClickUp HTTP %s; tentativa %d/4 em %ds.",
                        response.status_code,
                        attempt,
                        wait_s,
                    )
                    time.sleep(wait_s)
                    continue
                response.raise_for_status()
                if not response.content:
                    return {}
                payload = response.json()
                if not isinstance(payload, dict):
                    raise RuntimeError("Resposta invalida do ClickUp.")
                return payload
            except (requests.RequestException, ValueError) as exc:
                if attempt == 4:
                    raise RuntimeError("Falha ao consultar o ClickUp.") from exc
                wait_s = 2 ** (attempt - 1)
                logger.warning(
                    "Erro de rede no ClickUp; tentativa %d/4 em %ds: %s",
                    attempt,
                    wait_s,
                    exc.__class__.__name__,
                )
                time.sleep(wait_s)

        raise RuntimeError("Falha ao consultar o ClickUp.")
