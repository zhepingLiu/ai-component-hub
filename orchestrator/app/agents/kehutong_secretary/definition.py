from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from typing import Any

from ...batch.definition import BatchContext, BatchTaskSpec
from ...batch.models import TaskRecord
from ...batch.results import TaskExecutionResult
from ..batch_agent.definition import BatchAgentDefinition
from .client import (
    PermanentCustomerApiError,
    RetryableCustomerApiError,
    build_customer_provider,
)
from .result_delivery import publish_kehutong_result
from .schema import KehutongBatchPayload

logger = logging.getLogger(__name__)


class KehutongSecretaryBatchDefinition(BatchAgentDefinition):
    batch_type = "kehutong_secretary"
    version = "1"

    async def validate_business_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        return KehutongBatchPayload.model_validate(payload).model_dump(mode="json")

    async def prepare(self, ctx: BatchContext, batch_input: dict[str, Any]) -> dict[str, Any]:
        envelope = self.envelope(ctx)
        payload = KehutongBatchPayload.model_validate(envelope.payload)
        provider = build_customer_provider(self.agent_config(ctx))
        page = await provider.list_customer_page(
            payload.inputs.customer_list_request.model_dump(mode="json")
        )
        customer_ids = page.customer_ids
        if payload.options.deduplicate_customer_ids:
            customer_ids = list(dict.fromkeys(customer_ids))
        if len(customer_ids) > payload.options.max_customers:
            raise RuntimeError(
                f"customer count {len(customer_ids)} exceeds configured limit "
                f"{payload.options.max_customers}"
            )
        relations = []
        for customer_id in customer_ids:
            for emp_user_id in await provider.list_employee_ids(customer_id):
                relations.append({"customer_id": customer_id, "emp_user_id": emp_user_id})
        return {
            "pagination": {
                "pageNum": payload.inputs.customer_list_request.pageNum,
                "pageSize": payload.inputs.customer_list_request.pageSize,
                "totalNum": page.total_num,
                "customerCount": len(page.customer_ids),
            },
            "customer_relations": relations,
            "customer_data_request": payload.inputs.customer_data_request.model_dump(mode="json"),
            "agent_inputs": self.build_agent_inputs(),
            "agent_options": payload.options.agent_options,
        }

    def build_agent_inputs(self) -> dict[str, Any]:
        """Kehutong-specific base inputs merged with each customer's data."""
        return {}

    async def produce_tasks(
        self,
        ctx: BatchContext,
        batch_input: dict[str, Any],
        runtime_context: dict[str, Any],
    ) -> AsyncIterator[BatchTaskSpec]:
        relations = runtime_context["customer_relations"]
        if relations:
            yield BatchTaskSpec(
                business_key="all_customer_relations",
                payload={"groups": relations},
            )

    async def execute_task(
        self,
        ctx: BatchContext,
        task: TaskRecord,
        runtime_context: dict[str, Any],
    ) -> TaskExecutionResult:
        relations = task.payload["groups"]
        agent_request_id = f"{ctx.batch.batch_id}:{task.business_key}"
        config = self.agent_config(ctx)
        try:
            provider = build_customer_provider(config)
            groups = []
            for group_index, relation in enumerate(relations):
                customer_id = str(relation["customer_id"])
                emp_user_id = str(relation["emp_user_id"])
                aggregate_data = await provider.get_aggregate_data(
                    customer_id,
                    emp_user_id,
                    dict(runtime_context.get("customer_data_request") or {}),
                    batch_id=ctx.batch.batch_id,
                    group_index=group_index,
                )
                groups.append({
                    "customer_id": customer_id,
                    "emp_user_id": emp_user_id,
                    "aggregate_data": aggregate_data,
                })
        except PermanentCustomerApiError as exc:
            return TaskExecutionResult.permanent_failure("CUSTOMER_DATA_INVALID", str(exc))
        except RetryableCustomerApiError as exc:
            return TaskExecutionResult.retryable_failure("CUSTOMER_DATA_UNAVAILABLE", str(exc))
        except Exception as exc:
            return TaskExecutionResult.retryable_failure("CUSTOMER_DATA_ERROR", str(exc))

        agent_inputs = dict(runtime_context.get("agent_inputs") or {})
        customer_id_field = str(config.get("agent_customer_id_field", "customerId"))
        customer_data_field = str(config.get("agent_customer_data_field", "aggregateData"))
        request_id_field = str(config.get("agent_batch_request_id_field", "batchRequestId"))
        agent_inputs.pop(customer_id_field, None)
        agent_inputs[customer_data_field] = groups
        agent_inputs[request_id_field] = agent_request_id

        target_config = config.get("target_agent", {}) or {}
        if not isinstance(target_config, dict):
            return TaskExecutionResult.permanent_failure(
                "TARGET_AGENT_CONFIG_INVALID",
                "target_agent config must be an object",
            )
        try:
            from ..generic_agent.workflow import build_generic_agent_client

            agent_options = dict(runtime_context.get("agent_options") or {})
            row_counts = []
            for group in groups:
                messages = group["aggregate_data"].get("msgs")
                rows = messages.get("rows") if isinstance(messages, dict) else None
                row_counts.append(len(rows) if isinstance(rows, list) else None)
            logger.info({
                "event": "kehutong.aggregate_data.ready",
                "batch_id": ctx.batch.batch_id,
                "agent_request_id": agent_request_id,
                "aggregate_data_field": customer_data_field,
                "group_count": len(groups),
                "chat_row_counts": row_counts,
                "parameters_overridden": "parameters" in agent_options,
            })
            agent_result = await build_generic_agent_client(target_config).run(
                local_file_paths=[],
                inputs={"parameters": agent_inputs},
                options=agent_options,
            )
        except Exception as exc:
            return TaskExecutionResult.retryable_failure("TARGET_AGENT_ERROR", str(exc))
        if not agent_result.ok:
            return TaskExecutionResult.retryable_failure(
                "TARGET_AGENT_FAILED",
                agent_result.error or "target agent failed",
            )
        try:
            results = self.parse_group_results(agent_result.data, relations)
        except (ValueError, TypeError, KeyError) as exc:
            return TaskExecutionResult.retryable_failure("TARGET_AGENT_RESULT_INVALID", str(exc))
        return TaskExecutionResult.succeeded({
            "groups": results,
            "agent_request_id": agent_request_id,
        })

    @staticmethod
    def parse_group_results(data: Any, relations: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Match explicit identities; response order is not a reliable identifier."""
        answer = data.get("answer") if isinstance(data, dict) else None
        if isinstance(answer, str):
            answer = json.loads(answer)
        if not isinstance(answer, list):
            raise ValueError("multi-group answer must be an array of customer_id, emp_user_id, result objects")
        expected = {(r["customer_id"], r["emp_user_id"]) for r in relations}
        indexed = {}
        for item in answer:
            if not isinstance(item, dict) or "result" not in item:
                raise ValueError("each group answer must contain customer_id, emp_user_id and result")
            key = (item["customer_id"], item["emp_user_id"])
            if key not in expected or key in indexed:
                raise ValueError("group answer contains an unexpected or duplicate customer/employee pair")
            indexed[key] = {
                "customer_id": key[0], "emp_user_id": key[1],
                "result": {"answer": item["result"]},
            }
        if indexed.keys() != expected:
            raise ValueError("group answer is missing customer/employee pairs")
        return [indexed[(r["customer_id"], r["emp_user_id"])] for r in relations]

    async def finalize(self, ctx: BatchContext) -> dict[str, Any]:
        envelope = self.envelope(ctx)
        return await publish_kehutong_result(
            ctx=ctx,
            request_id=envelope.request_id,
            agent_name=envelope.agent_name,
            agent_config=self.agent_config(ctx),
        )

    async def _complete_agent_request(
        self,
        ctx: BatchContext,
        *,
        status: str,
        result: dict[str, Any] | None,
        error: str | None,
    ) -> None:
        # Preserve pagination metadata even when finalization/delivery fails.
        delivered = dict(result or {})
        delivered.update(ctx.batch.runtime_context.get("pagination", {}))
        await super()._complete_agent_request(
            ctx, status=status, result=delivered, error=error,
        )
