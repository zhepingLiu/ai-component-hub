from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Protocol
from uuid import uuid4

import httpx

from .schema import CustomerListRequest, CustomerProviderConfig, HttpApiConfig

logger = logging.getLogger(__name__)


class RetryableCustomerApiError(RuntimeError):
    pass


class PermanentCustomerApiError(RuntimeError):
    pass


@dataclass(frozen=True)
class CustomerPage:
    customer_ids: list[str]
    last_id: int


class CustomerDataProvider(Protocol):
    async def list_customer_page(self, request: dict[str, Any]) -> CustomerPage: ...

    async def list_customer_ids(self, request: dict[str, Any]) -> list[str]: ...

    async def list_employee_ids(self, customer_id: str) -> list[str]: ...

    async def get_aggregate_data(
        self, customer_id: str, emp_user_id: str, request: dict[str, Any],
        *, batch_id: str | None = None, group_index: int | None = None,
    ) -> Any: ...


class HttpCustomerDataProvider:
    def __init__(self, config: CustomerProviderConfig):
        self.config = config

    async def list_customer_ids(self, request: dict[str, Any]) -> list[str]:
        return (await self.list_customer_page(request)).customer_ids

    async def list_customer_page(self, request: dict[str, Any]) -> CustomerPage:
        api = self.config.customer_list_api
        customer_request = CustomerListRequest.model_validate(request).model_dump(exclude_none=True)
        path = api.response.customer_ids_path or "data"
        payload = await self._request(
            api,
            customer_request,
            extra_headers=self._customer_api_headers(),
        )
        customer_records = self._extract(payload, path)
        if not isinstance(customer_records, list):
            raise PermanentCustomerApiError(
                f"customer id response path '{path}' did not resolve to a list"
            )
        customer_ids: list[str] = []
        last_id = customer_request["last_id"]
        for index, record in enumerate(customer_records):
            if (
                not isinstance(record, dict)
                or not isinstance(record.get("cust_no"), str)
                or not record["cust_no"].strip()
            ):
                raise PermanentCustomerApiError(
                    f"customer response item at index {index} requires string cust_no"
                )
            record_id = record.get("id")
            if type(record_id) is not int or record_id < 0:
                raise PermanentCustomerApiError(
                    f"customer response item at index {index} requires non-negative integer id"
                )
            last_id = max(last_id, record_id)
            customer_ids.append(record["cust_no"])
        return CustomerPage(customer_ids=customer_ids, last_id=last_id)

    async def list_employee_ids(self, customer_id: str) -> list[str]:
        payload = await self._request(
            self.config.customer_relations_api,
            {"customer_id": customer_id},
            extra_headers=self._customer_api_headers(),
        )
        if not isinstance(payload, dict) or payload.get("stateCode") != "0000":
            raise RetryableCustomerApiError("customer relations API did not return stateCode '0000'")
        records = self._extract(payload, "data")
        if not isinstance(records, list):
            raise PermanentCustomerApiError("customer relations response 'data' is not a list")
        employee_ids = []
        for index, record in enumerate(records):
            if (
                not isinstance(record, dict)
                or record.get("customer_id") != customer_id
                or not isinstance(record.get("emp_user_id"), str)
                or not record["emp_user_id"].strip()
            ):
                raise PermanentCustomerApiError(
                    f"invalid customer relation at index {index} for customer {customer_id}"
                )
            employee_ids.append(record["emp_user_id"])
        return list(dict.fromkeys(employee_ids))

    async def get_aggregate_data(
        self,
        customer_id: str,
        emp_user_id: str,
        request: dict[str, Any],
        *,
        batch_id: str | None = None,
        group_index: int | None = None,
    ) -> dict[str, Any]:
        data_dt = self._format_data_date(request.get("dataDate"))
        follow_plan, messages, dynamic, briefing = await asyncio.gather(
            self._get_follow_plan(customer_id),
            self._get_all_chat_messages(
                customer_id, emp_user_id, data_dt, batch_id=batch_id, group_index=group_index
            ),
            self._get_customer_dynamic(customer_id),
            self._get_customer_briefing(customer_id, emp_user_id),
        )
        return {
            "follow_plan": follow_plan, "msgs": messages,
            "customer_dynamic": dynamic, "customer_briefing": briefing,
        }

    async def _get_customer_dynamic(self, customer_id: str) -> list[Any]:
        return await self._get_customer_records(
            self.config.customer_dynamic_api, {"external_user_id": customer_id}
        )

    async def _get_customer_records(
        self, api: HttpApiConfig, request: dict[str, Any]
    ) -> list[Any]:
        payload = await self._request(
            api, request, extra_headers=self._customer_api_headers()
        )
        if not isinstance(payload, dict) or payload.get("stateCode") != "0000":
            raise RetryableCustomerApiError(
                f"customer API {api.url} did not return stateCode '0000'"
            )
        records = self._extract(payload, "data")
        if not isinstance(records, list):
            raise PermanentCustomerApiError(f"customer API {api.url} response 'data' is not a list")
        return records

    async def _get_customer_briefing(self, customer_id: str, emp_user_id: str) -> str:
        records = await self._get_customer_records(
            self.config.customer_briefing_api,
            {"customer_id": customer_id, "emp_user_id": emp_user_id},
        )
        if not records:
            return ""
        segments: dict[int, str] = {}
        file_name = records[0].get("file_name") if isinstance(records[0], dict) else None
        for record in records:
            if not isinstance(record, dict) or not isinstance(record.get("content"), str):
                raise PermanentCustomerApiError("briefing segment requires string content")
            if record.get("file_name") != file_name:
                raise PermanentCustomerApiError("briefing response contains multiple files")
            numbers = []
            for key in ("segment_no", "total_segments"):
                value = record.get(key)
                if not (
                    type(value) is int
                    or (isinstance(value, str) and value.isascii() and value.isdigit())
                ):
                    raise PermanentCustomerApiError(f"briefing {key} must be a positive integer")
                numbers.append(int(value))
            segment_no, total = numbers
            if total != len(records) or not 1 <= segment_no <= total or segment_no in segments:
                raise PermanentCustomerApiError("briefing segments are incomplete, duplicated or inconsistent")
            segments[segment_no] = record["content"]
        return "".join(segments[number] for number in sorted(segments))

    async def _get_follow_plan(self, customer_id: str) -> list[Any]:
        payload = await self._request(
            self.config.follow_plan_api,
            {"target_id": customer_id},
            extra_headers=self._customer_api_headers(),
        )
        follow_plan = self._extract(payload, "data")
        if not isinstance(follow_plan, list):
            raise PermanentCustomerApiError("follow plan response 'data' is not a list")
        return follow_plan

    async def _get_all_chat_messages(
        self,
        customer_id: str,
        emp_user_id: str,
        data_dt: str,
        *,
        batch_id: str | None = None,
        group_index: int | None = None,
    ) -> dict[str, Any]:
        page_num = 1
        page_size = 2000
        all_rows: list[Any] = []
        aggregate: dict[str, Any] | None = None

        while True:
            headers = self._customer_api_headers()
            payload = await self._request(
                self.config.chat_messages_api,
                {
                    "to_list": customer_id,
                    "from1": emp_user_id,
                    "data_dt": data_dt,
                    "pageNum": page_num,
                    "pageSize": page_size,
                },
                extra_headers=headers,
            )
            page = self._extract(payload, "data")
            if not isinstance(page, dict):
                raise PermanentCustomerApiError("chat response 'data' is not an object")
            rows = page.get("rows")
            if not isinstance(rows, list):
                raise PermanentCustomerApiError("chat response 'data.rows' is not a list")
            try:
                total_num = int(page["totalNum"])
            except (KeyError, TypeError, ValueError) as exc:
                raise PermanentCustomerApiError(
                    "chat response 'data.totalNum' is not a valid integer"
                ) from exc

            logger.info({
                "event": "kehutong.chat_messages.page",
                "batch_id": batch_id,
                "group_index": group_index,
                "upstream_trace_id": headers["traceId"],
                "data_dt": data_dt,
                "page_num": page_num,
                "page_size": page_size,
                "state_code": payload.get("stateCode"),
                "total_num": total_num,
                "row_count": len(rows),
            })

            if aggregate is None:
                aggregate = dict(page)
            all_rows.extend(rows)
            if len(all_rows) >= total_num:
                aggregate["rows"] = all_rows
                aggregate["totalNum"] = total_num
                aggregate["pageNum"] = 1
                aggregate["pageSize"] = page_size
                return aggregate
            if not rows:
                raise PermanentCustomerApiError(
                    "chat pagination returned an empty page before totalNum was reached"
                )
            page_num += 1

    async def _request(
        self,
        api: HttpApiConfig,
        request: dict[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> Any:
        url = api.url
        body = {**api.static_body, **request}

        try:
            headers = {**self.config.headers, **(extra_headers or {})}
            async with httpx.AsyncClient(timeout=self.config.timeout_seconds) as client:
                if api.method == "GET":
                    response = await client.get(
                        url,
                        params=body,
                        headers=headers,
                    )
                else:
                    response = await client.post(
                        url,
                        json=body,
                        headers=headers,
                    )
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            raise RetryableCustomerApiError(str(exc)) from exc

        if response.status_code in self.config.retryable_status_codes:
            raise RetryableCustomerApiError(
                f"customer API returned HTTP {response.status_code}: {response.text[:500]}"
            )
        if response.status_code >= 400:
            raise PermanentCustomerApiError(
                f"customer API returned HTTP {response.status_code}: {response.text[:500]}"
            )
        try:
            return response.json()
        except ValueError as exc:
            raise RetryableCustomerApiError("customer API returned non-JSON response") from exc

    @staticmethod
    def _extract(payload: Any, path: str) -> Any:
        current = payload
        for segment in (part for part in path.split(".") if part):
            if not isinstance(current, dict) or segment not in current:
                raise PermanentCustomerApiError(f"response path not found: {path}")
            current = current[segment]
        return current

    @staticmethod
    def _customer_api_headers() -> dict[str, str]:
        return {"channelSystem": "AB", "traceId": str(uuid4())}

    @staticmethod
    def _format_data_date(value: Any) -> str:
        if isinstance(value, datetime):
            return value.strftime("%Y%m%d")
        if isinstance(value, date):
            return value.strftime("%Y%m%d")
        if isinstance(value, str):
            compact = value.replace("-", "")
            if len(compact) == 8 and compact.isdigit():
                return compact
        raise PermanentCustomerApiError("dataDate must be a date in YYYY-MM-DD or YYYYMMDD format")


def build_customer_provider(agent_config: dict[str, Any]) -> CustomerDataProvider:
    config = CustomerProviderConfig.model_validate(agent_config.get("customer_provider", {}))
    return HttpCustomerDataProvider(config)
