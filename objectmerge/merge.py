from __future__ import annotations

import copy
import datetime
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable

from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import models, transaction
from django.db.models import ProtectedError

KEEP_TARGET = object()


def _object_label(obj: models.Model) -> str:
    return f"{obj._meta.label}:{obj.pk}"


def _model_label(model: type[models.Model]) -> str:
    return model._meta.label


def _serialize_value(value):
    if isinstance(value, models.Model):
        return _object_label(value)
    if isinstance(value, (datetime.date, datetime.datetime, datetime.time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [_serialize_value(item) for item in value]
    if isinstance(value, set):
        return sorted(_serialize_value(item) for item in value)
    if isinstance(value, dict):
        return {str(key): _serialize_value(val) for key, val in value.items()}
    return value


def is_empty_merge_value(value) -> bool:
    return value is None or value == "" or value == [] or value == {}


@dataclass
class MergeIssue:
    resource: str
    reason: str
    target_value: Any = None
    source_value: Any = None
    target_object: str | None = None
    source_object: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "resource": self.resource,
            "reason": self.reason,
            "target_value": _serialize_value(self.target_value),
            "source_value": _serialize_value(self.source_value),
            "target_object": self.target_object,
            "source_object": self.source_object,
            "details": _serialize_value(self.details),
        }


@dataclass
class FieldUpdate:
    field: str
    attr_name: str
    old_value: Any
    new_value: Any

    def as_dict(self) -> dict[str, Any]:
        return {
            "field": self.field,
            "old_value": _serialize_value(self.old_value),
            "new_value": _serialize_value(self.new_value),
        }


@dataclass
class RelationUpdate:
    resource: str
    relation_name: str
    model_label: str
    field_name: str
    strategy: str
    count: int
    source_pks: tuple[Any, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "resource": self.resource,
            "relation_name": self.relation_name,
            "model_label": self.model_label,
            "field_name": self.field_name,
            "strategy": self.strategy,
            "count": self.count,
            "source_pks": _serialize_value(self.source_pks),
            "details": _serialize_value(self.details),
        }


@dataclass
class FieldMergeContext:
    target: models.Model
    source: models.Model
    field: models.Field
    target_value: Any
    source_value: Any
    normalized_target_value: Any
    normalized_source_value: Any
    policy: "MergePolicy"


@dataclass
class FieldMergeDecision:
    value: Any = KEEP_TARGET
    conflicts: list[MergeIssue] = field(default_factory=list)
    blocking_errors: list[MergeIssue] = field(default_factory=list)

    @property
    def has_update(self) -> bool:
        return self.value is not KEEP_TARGET


@dataclass
class RelationMergeContext:
    target: models.Model
    source: models.Model
    relation: Any
    policy: "MergePolicy"
    commit: bool


@dataclass
class RelationMergeDecision:
    updates: list[RelationUpdate] = field(default_factory=list)
    conflicts: list[MergeIssue] = field(default_factory=list)
    blocking_errors: list[MergeIssue] = field(default_factory=list)


@dataclass
class MergeResult:
    target_object: str
    source_object: str
    commit_requested: bool
    committed: bool = False
    field_updates: list[FieldUpdate] = field(default_factory=list)
    relation_updates: list[RelationUpdate] = field(default_factory=list)
    deletions: list[str] = field(default_factory=list)
    conflicts: list[MergeIssue] = field(default_factory=list)
    blocking_errors: list[MergeIssue] = field(default_factory=list)

    @property
    def can_commit(self) -> bool:
        return not self.blocking_errors

    def as_dict(self) -> dict[str, Any]:
        return {
            "target_object": self.target_object,
            "source_object": self.source_object,
            "commit_requested": self.commit_requested,
            "committed": self.committed,
            "can_commit": self.can_commit,
            "field_updates": [update.as_dict() for update in self.field_updates],
            "relation_updates": [update.as_dict() for update in self.relation_updates],
            "deletions": list(self.deletions),
            "conflicts": [issue.as_dict() for issue in self.conflicts],
            "blocking_errors": [issue.as_dict() for issue in self.blocking_errors],
        }


@dataclass
class MergePolicy:
    include_fields: set[str] | None = None
    exclude_fields: set[str] = field(default_factory=set)
    include_relationships: set[str] | None = None
    exclude_relationships: set[str] = field(default_factory=set)
    field_normalizers: dict[str, Callable[[Any], Any]] = field(default_factory=dict)
    field_handlers: dict[str, Callable[[FieldMergeContext], FieldMergeDecision]] = (
        field(default_factory=dict)
    )
    relation_handlers: dict[
        str,
        Callable[[RelationMergeContext], RelationMergeDecision | RelationUpdate | None],
    ] = field(default_factory=dict)
    ignored_related_models: set[type[models.Model]] = field(default_factory=set)
    validate_target: bool = False
    validation_exclude_fields: set[str] = field(default_factory=set)
    delete_source: bool = True
    allow_source_delete_with_excluded_relationships: bool = False
    after_merge: Callable[[MergeResult, models.Model, models.Model], None] | None = None

    def __post_init__(self):
        if self.include_fields is not None:
            self.include_fields = set(self.include_fields)
        self.exclude_fields = set(self.exclude_fields)
        if self.include_relationships is not None:
            self.include_relationships = set(self.include_relationships)
        self.exclude_relationships = set(self.exclude_relationships)
        self.validation_exclude_fields = set(self.validation_exclude_fields)
        self.ignored_related_models = set(self.ignored_related_models)


class MergeBlockedError(Exception):
    def __init__(self, result: MergeResult):
        super().__init__("Object merge is blocked by validation errors.")
        self.result = result


class ObjectMerger:
    def __init__(self, *, policy: MergePolicy | None = None):
        self.policy = policy or MergePolicy()

    def merge(
        self,
        *,
        target: models.Model,
        source: models.Model,
        commit: bool = False,
        raise_on_blocked: bool = False,
    ) -> MergeResult:
        self._validate_pair(target=target, source=source)
        if commit:
            return self.merge_by_pk(
                model=target.__class__,
                target_pk=target.pk,
                source_pk=source.pk,
                commit=True,
                using=target._state.db or source._state.db,
                raise_on_blocked=raise_on_blocked,
            )

        result = self._build_plan(target=target, source=source, commit_requested=False)
        if result.blocking_errors and raise_on_blocked:
            raise MergeBlockedError(result)
        return result

    def merge_by_pk(
        self,
        *,
        model: type[models.Model],
        target_pk,
        source_pk,
        commit: bool = False,
        using: str | None = None,
        raise_on_blocked: bool = False,
    ) -> MergeResult:
        if target_pk == source_pk:
            raise ValueError("Cannot merge an object into itself.")

        manager = model._default_manager.db_manager(using)
        if not commit:
            target = manager.get(pk=target_pk)
            source = manager.get(pk=source_pk)
            result = self._build_plan(
                target=target, source=source, commit_requested=False
            )
            if result.blocking_errors and raise_on_blocked:
                raise MergeBlockedError(result)
            return result

        with transaction.atomic(using=using):
            locked_queryset = manager.all().select_related(None).select_for_update()
            target = locked_queryset.get(pk=target_pk)
            source = locked_queryset.get(pk=source_pk)
            result = self._build_plan(
                target=target, source=source, commit_requested=True
            )
            if result.blocking_errors:
                if raise_on_blocked:
                    raise MergeBlockedError(result)
                return result

            self._execute_plan(target=target, source=source, result=result, using=using)
            result.committed = True
            if self.policy.after_merge is not None:
                self.policy.after_merge(result, target, source)
            return result

    def _validate_pair(self, *, target: models.Model, source: models.Model):
        if target._meta.concrete_model is not source._meta.concrete_model:
            raise ValueError("Merged objects must be instances of the same model.")
        if target.pk is None or source.pk is None:
            raise ValueError("Merged objects must be saved before merging.")
        if target.pk == source.pk:
            raise ValueError("Cannot merge an object into itself.")

    def _build_plan(
        self, *, target: models.Model, source: models.Model, commit_requested: bool
    ) -> MergeResult:
        self._validate_pair(target=target, source=source)
        result = MergeResult(
            target_object=_object_label(target),
            source_object=_object_label(source),
            commit_requested=commit_requested,
        )
        self._plan_field_updates(target=target, source=source, result=result)
        self._plan_source_owned_unique_field_conflicts(
            target=target, source=source, result=result
        )
        self._plan_reverse_relationships(target=target, source=source, result=result)
        self._plan_direct_many_to_many(target=target, source=source, result=result)
        self._plan_source_deletion(target=target, source=source, result=result)
        if self.policy.validate_target:
            self._validate_planned_target(target=target, result=result)
        return result

    def _plan_field_updates(
        self, *, target: models.Model, source: models.Model, result: MergeResult
    ):
        for model_field in target._meta.concrete_fields:
            if not self._should_merge_field(model_field):
                continue

            target_value = model_field.value_from_object(target)
            source_value = model_field.value_from_object(source)
            normalized_target = self._normalize_field_value(model_field, target_value)
            normalized_source = self._normalize_field_value(model_field, source_value)
            handler = self.policy.field_handlers.get(model_field.name)
            if handler is not None:
                decision = handler(
                    FieldMergeContext(
                        target=target,
                        source=source,
                        field=model_field,
                        target_value=target_value,
                        source_value=source_value,
                        normalized_target_value=normalized_target,
                        normalized_source_value=normalized_source,
                        policy=self.policy,
                    )
                )
                result.conflicts.extend(decision.conflicts)
                result.blocking_errors.extend(decision.blocking_errors)
                if decision.has_update:
                    result.field_updates.append(
                        FieldUpdate(
                            field=model_field.name,
                            attr_name=model_field.attname,
                            old_value=target_value,
                            new_value=decision.value,
                        )
                    )
                continue

            if is_empty_merge_value(target_value) and not is_empty_merge_value(
                source_value
            ):
                result.field_updates.append(
                    FieldUpdate(
                        field=model_field.name,
                        attr_name=model_field.attname,
                        old_value=target_value,
                        new_value=source_value,
                    )
                )
                continue

            if is_empty_merge_value(source_value):
                continue

            if normalized_target != normalized_source:
                result.conflicts.append(
                    MergeIssue(
                        resource=f"{target._meta.label}.{model_field.name}",
                        reason="field_conflict",
                        target_value=target_value,
                        source_value=source_value,
                        target_object=_object_label(target),
                        source_object=_object_label(source),
                    )
                )

    def _should_merge_field(self, model_field: models.Field) -> bool:
        if model_field.primary_key:
            return False
        if getattr(model_field, "auto_created", False):
            return False
        if getattr(model_field, "auto_now", False) or getattr(
            model_field, "auto_now_add", False
        ):
            return False
        if self.policy.include_fields is not None:
            return model_field.name in self.policy.include_fields
        return model_field.name not in self.policy.exclude_fields

    def _normalize_field_value(self, model_field: models.Field, value):
        normalizer = self.policy.field_normalizers.get(model_field.name)
        if normalizer is None:
            return value
        return normalizer(value)

    def _plan_source_owned_unique_field_conflicts(
        self, *, target: models.Model, source: models.Model, result: MergeResult
    ):
        if self.policy.delete_source:
            return

        for field_name in self._field_update_names_requiring_source_delete(
            target=target, source=source, result=result
        ):
            update = next(
                update for update in result.field_updates if update.field == field_name
            )
            result.blocking_errors.append(
                MergeIssue(
                    resource=f"{target._meta.label}.{field_name}",
                    reason="source_unique_field_conflict",
                    target_value=update.old_value,
                    source_value=update.new_value,
                    target_object=_object_label(target),
                    source_object=_object_label(source),
                    details={"field": field_name},
                )
            )

    def _plan_reverse_relationships(
        self, *, target: models.Model, source: models.Model, result: MergeResult
    ):
        for relation in target._meta.related_objects:
            if relation.related_model in self.policy.ignored_related_models:
                continue
            if self._is_explicit_through_many_to_many(relation):
                continue
            if self._relationship_is_excluded(relation):
                self._block_delete_if_excluded_relation_has_rows(
                    target=target, source=source, relation=relation, result=result
                )
                continue
            if not self._should_merge_relationship(relation):
                self._block_delete_if_excluded_relation_has_rows(
                    target=target, source=source, relation=relation, result=result
                )
                continue

            handler_entry = self._get_relation_handler_entry(relation)
            handler = handler_entry[1] if handler_entry is not None else None
            if handler is not None:
                decision = handler(
                    RelationMergeContext(
                        target=target,
                        source=source,
                        relation=relation,
                        policy=self.policy,
                        commit=False,
                    )
                )
                decision = self._coerce_relation_decision(decision)
                result.conflicts.extend(decision.conflicts)
                result.blocking_errors.extend(decision.blocking_errors)
                for update in decision.updates:
                    if update.strategy == "custom":
                        update.details.setdefault("handler_key", handler_entry[0])
                    result.relation_updates.append(update)
                continue

            if relation.one_to_one:
                self._plan_reverse_one_to_one(
                    target=target, source=source, relation=relation, result=result
                )
            elif relation.one_to_many:
                self._plan_reverse_many_to_one(
                    target=target, source=source, relation=relation, result=result
                )
            elif relation.many_to_many:
                self._plan_reverse_many_to_many(
                    target=target, source=source, relation=relation, result=result
                )

    def _plan_direct_many_to_many(
        self, *, target: models.Model, source: models.Model, result: MergeResult
    ):
        for model_field in target._meta.many_to_many:
            if not model_field.remote_field.through._meta.auto_created:
                continue
            if self.policy.include_relationships is not None:
                if model_field.name not in self.policy.include_relationships:
                    continue
            if model_field.name in self.policy.exclude_relationships:
                continue

            manager = getattr(source, model_field.name)
            source_pks = tuple(manager.values_list("pk", flat=True))
            if not source_pks:
                continue
            result.relation_updates.append(
                RelationUpdate(
                    resource=f"{target._meta.label}.{model_field.name}",
                    relation_name=model_field.name,
                    model_label=_model_label(model_field.remote_field.model),
                    field_name=model_field.name,
                    strategy="m2m_union",
                    count=len(source_pks),
                    source_pks=source_pks,
                    details={"manager_name": model_field.name},
                )
            )

    def _relationship_keys(self, relation) -> set[str]:
        keys = {relation.name}
        accessor_name = relation.get_accessor_name()
        if accessor_name:
            keys.add(accessor_name)
        related_model = relation.related_model
        relation_field = getattr(relation, "field", None)
        if relation_field is not None:
            keys.add(f"{related_model._meta.label}.{relation_field.name}")
            keys.add(f"{related_model._meta.label_lower}.{relation_field.name}")
        return keys

    def _relationship_is_excluded(self, relation) -> bool:
        return bool(
            self._relationship_keys(relation) & self.policy.exclude_relationships
        )

    def _should_merge_relationship(self, relation) -> bool:
        if self.policy.include_relationships is None:
            return True
        return bool(
            self._relationship_keys(relation) & self.policy.include_relationships
        )

    def _get_relation_handler_entry(self, relation):
        keys = self._relationship_keys(relation)
        for key in keys:
            handler = self.policy.relation_handlers.get(key)
            if handler is not None:
                return key, handler
        return None

    def _coerce_relation_decision(self, decision) -> RelationMergeDecision:
        if decision is None:
            return RelationMergeDecision()
        if isinstance(decision, RelationUpdate):
            return RelationMergeDecision(updates=[decision])
        return decision

    def _is_explicit_through_many_to_many(self, relation) -> bool:
        return (
            relation.many_to_many
            and hasattr(relation, "through")
            and not relation.through._meta.auto_created
        )

    def _plan_reverse_one_to_one(
        self,
        *,
        target: models.Model,
        source: models.Model,
        relation,
        result: MergeResult,
    ):
        source_related = self._get_reverse_one_to_one(source, relation)
        if source_related is None:
            return

        target_related = self._get_reverse_one_to_one(target, relation)
        if target_related is not None:
            result.blocking_errors.append(
                MergeIssue(
                    resource=self._relation_resource(relation),
                    reason="one_to_one_relation_conflict",
                    target_object=_object_label(target),
                    source_object=_object_label(source),
                    details={
                        "target_related_object": _object_label(target_related),
                        "source_related_object": _object_label(source_related),
                    },
                )
            )
            return

        result.relation_updates.append(
            RelationUpdate(
                resource=self._relation_resource(relation),
                relation_name=relation.name,
                model_label=_model_label(relation.related_model),
                field_name=relation.field.name,
                strategy="one_to_one_update",
                count=1,
                source_pks=(source_related.pk,),
            )
        )

    def _get_reverse_one_to_one(self, obj: models.Model, relation):
        accessor_name = relation.get_accessor_name()
        try:
            return getattr(obj, accessor_name)
        except ObjectDoesNotExist:
            return None

    def _plan_reverse_many_to_one(
        self,
        *,
        target: models.Model,
        source: models.Model,
        relation,
        result: MergeResult,
    ):
        source_qs = relation.related_model._default_manager.db_manager(
            self._db_for_merge(target=target, source=source)
        ).filter(
            **{relation.field.name: source}
        )
        source_pks = tuple(source_qs.values_list("pk", flat=True))
        if not source_pks:
            return

        blocking_errors_before = len(result.blocking_errors)
        self._detect_unique_relation_conflicts(
            target=target,
            source=source,
            relation=relation,
            source_qs=source_qs,
            result=result,
        )
        if len(result.blocking_errors) > blocking_errors_before:
            return

        result.relation_updates.append(
            RelationUpdate(
                resource=self._relation_resource(relation),
                relation_name=relation.name,
                model_label=_model_label(relation.related_model),
                field_name=relation.field.name,
                strategy="bulk_update",
                count=len(source_pks),
                source_pks=source_pks,
            )
        )

    def _plan_reverse_many_to_many(
        self,
        *,
        target: models.Model,
        source: models.Model,
        relation,
        result: MergeResult,
    ):
        if not relation.through._meta.auto_created:
            return
        accessor_name = relation.get_accessor_name()
        manager = getattr(source, accessor_name)
        source_pks = tuple(manager.values_list("pk", flat=True))
        if not source_pks:
            return
        result.relation_updates.append(
            RelationUpdate(
                resource=self._relation_resource(relation),
                relation_name=relation.name,
                model_label=_model_label(relation.related_model),
                field_name=relation.field.name,
                strategy="m2m_union",
                count=len(source_pks),
                source_pks=source_pks,
                details={"manager_name": accessor_name},
            )
        )

    def _detect_unique_relation_conflicts(
        self,
        *,
        target: models.Model,
        source: models.Model,
        relation,
        source_qs,
        result: MergeResult,
    ):
        field_sets = [
            fields
            for fields in self._unique_field_sets(relation.related_model)
            if relation.field.name in fields
        ]
        if not field_sets:
            return

        seen_source_keys: dict[tuple[Any, ...], Any] = {}
        rows = list(source_qs)
        for fields in field_sets:
            seen_source_keys.clear()
            for row in rows:
                lookup = self._constraint_lookup_for_row(
                    row=row,
                    target=target,
                    relation=relation,
                    fields=fields,
                )
                key = lookup
                existing_source_pk = seen_source_keys.get(key)
                if existing_source_pk is not None:
                    result.blocking_errors.append(
                        MergeIssue(
                            resource=self._relation_resource(relation),
                            reason="source_unique_relation_conflict",
                            target_object=_object_label(target),
                            source_object=_object_label(source),
                            details={
                                "constraint": fields,
                                "source_related_object": _object_label(row),
                                "conflicting_source_related_pk": existing_source_pk,
                            },
                        )
                    )
                    continue
                seen_source_keys[key] = row.pk

                existing = relation.related_model._default_manager.db_manager(
                    source_qs.db
                ).filter(
                    **dict(lookup)
                ).first()
                if existing is not None:
                    result.blocking_errors.append(
                        MergeIssue(
                            resource=self._relation_resource(relation),
                            reason="unique_relation_conflict",
                            target_object=_object_label(target),
                            source_object=_object_label(source),
                            details={
                                "constraint": fields,
                                "target_related_object": _object_label(existing),
                                "source_related_object": _object_label(row),
                            },
                        )
                    )

    def _unique_field_sets(self, model: type[models.Model]) -> list[tuple[str, ...]]:
        field_sets: list[tuple[str, ...]] = []
        unique_together = model._meta.unique_together or []
        if unique_together and isinstance(unique_together[0], str):
            unique_together = [unique_together]
        field_sets.extend(tuple(fields) for fields in unique_together)

        for constraint in model._meta.constraints:
            if isinstance(constraint, models.UniqueConstraint) and constraint.fields:
                field_sets.append(tuple(constraint.fields))

        for model_field in model._meta.fields:
            if model_field.unique:
                field_sets.append((model_field.name,))

        return field_sets

    def _field_update_names_requiring_source_delete(
        self, *, target: models.Model, source: models.Model, result: MergeResult
    ) -> set[str]:
        if not result.field_updates:
            return set()

        updates_by_field = {update.field: update for update in result.field_updates}
        updated_field_names = set(updates_by_field)
        planned_values: dict[str, Any] = {}
        source_values: dict[str, Any] = {}

        for model_field in target._meta.concrete_fields:
            update = updates_by_field.get(model_field.name)
            planned_values[model_field.name] = (
                update.new_value
                if update is not None
                else model_field.value_from_object(target)
            )
            source_values[model_field.name] = model_field.value_from_object(source)

        requiring_source_delete: set[str] = set()
        for fields in self._unique_field_sets(target._meta.concrete_model):
            if not updated_field_names.intersection(fields):
                continue
            if any(field_name not in planned_values for field_name in fields):
                continue
            if any(planned_values[field_name] is None for field_name in fields):
                continue
            if all(
                planned_values[field_name] == source_values[field_name]
                for field_name in fields
            ):
                requiring_source_delete.update(updated_field_names.intersection(fields))

        return requiring_source_delete

    def _constraint_lookup_for_row(
        self, *, row: models.Model, target: models.Model, relation, fields
    ) -> tuple[tuple[str, Any], ...]:
        lookup = []
        for field_name in fields:
            if field_name == relation.field.name:
                lookup.append((field_name, target))
                continue
            model_field = row._meta.get_field(field_name)
            if isinstance(model_field, (models.ForeignKey, models.OneToOneField)):
                lookup.append((model_field.attname, getattr(row, model_field.attname)))
            else:
                lookup.append((field_name, getattr(row, field_name)))
        return tuple(lookup)

    def _relation_resource(self, relation) -> str:
        return f"{relation.related_model._meta.label}.{relation.field.name}"

    def _block_delete_if_excluded_relation_has_rows(
        self,
        *,
        target: models.Model,
        source: models.Model,
        relation,
        result: MergeResult,
    ):
        if not self.policy.delete_source:
            return
        if self.policy.allow_source_delete_with_excluded_relationships:
            return
        if relation.many_to_many:
            accessor_name = relation.get_accessor_name()
            if accessor_name and getattr(source, accessor_name).exists():
                result.blocking_errors.append(
                    MergeIssue(
                        resource=self._relation_resource(relation),
                        reason="excluded_relation_has_source_rows",
                        target_object=_object_label(target),
                        source_object=_object_label(source),
                        details={"relation": relation.name},
                    )
                )
            return

        related_model = relation.related_model
        relation_field = relation.field
        if related_model._default_manager.db_manager(
            self._db_for_merge(target=target, source=source)
        ).filter(
            **{relation_field.name: source}
        ).exists():
            result.blocking_errors.append(
                MergeIssue(
                    resource=self._relation_resource(relation),
                    reason="excluded_relation_has_source_rows",
                    target_object=_object_label(target),
                    source_object=_object_label(source),
                    details={"relation": relation.name},
                )
            )

    def _db_for_merge(
        self, *, target: models.Model, source: models.Model
    ) -> str | None:
        return target._state.db or source._state.db

    def _plan_source_deletion(
        self, *, target: models.Model, source: models.Model, result: MergeResult
    ):
        if self.policy.delete_source:
            result.deletions.append(_object_label(source))

    def _validate_planned_target(self, *, target: models.Model, result: MergeResult):
        planned_target = copy.copy(target)
        for update in result.field_updates:
            setattr(planned_target, update.attr_name, update.new_value)
        try:
            planned_target.full_clean(
                exclude=list(self.policy.validation_exclude_fields)
            )
        except ValidationError as exc:
            result.blocking_errors.append(
                MergeIssue(
                    resource=_object_label(target),
                    reason="target_validation_failed",
                    target_object=_object_label(target),
                    details={"errors": exc.message_dict},
                )
            )

    def _execute_plan(
        self,
        *,
        target: models.Model,
        source: models.Model,
        result: MergeResult,
        using: str | None,
    ):
        post_delete_update_names = (
            self._field_update_names_requiring_source_delete(
                target=target, source=source, result=result
            )
            if self.policy.delete_source
            else set()
        )
        pre_delete_updates = []
        post_delete_updates = []
        for update in result.field_updates:
            if update.field in post_delete_update_names:
                post_delete_updates.append(update)
            else:
                pre_delete_updates.append(update)

        if pre_delete_updates:
            for update in pre_delete_updates:
                setattr(target, update.attr_name, update.new_value)
            target.save(
                update_fields=sorted({update.field for update in pre_delete_updates}),
                using=using,
            )

        for update in result.relation_updates:
            if update.strategy in {"bulk_update", "one_to_one_update"}:
                model = self._model_for_label(update.model_label)
                model._default_manager.db_manager(using).filter(
                    pk__in=update.source_pks
                ).update(**{update.field_name: target})
            elif update.strategy == "m2m_union":
                manager_name = update.details["manager_name"]
                target_manager = getattr(target, manager_name)
                source_manager = getattr(source, manager_name)
                target_manager.add(*update.source_pks)
                source_manager.clear()
            elif update.strategy == "custom":
                handler_key = update.details.get("handler_key", update.relation_name)
                handler = self.policy.relation_handlers.get(handler_key)
                if handler is not None:
                    decision = handler(
                        RelationMergeContext(
                            target=target,
                            source=source,
                            relation=None,
                            policy=self.policy,
                            commit=True,
                        )
                    )
                    decision = self._coerce_relation_decision(decision)
                    result.conflicts.extend(decision.conflicts)
                    if decision.blocking_errors:
                        result.blocking_errors.extend(decision.blocking_errors)
                        raise MergeBlockedError(result)

        if self.policy.delete_source:
            source_pk = source.pk
            try:
                source.delete(using=using)
                source.pk = source_pk
            except ProtectedError as exc:
                result.blocking_errors.append(
                    MergeIssue(
                        resource=_object_label(source),
                        reason="source_delete_protected",
                        source_object=_object_label(source),
                        details={
                            "protected_objects": [
                                str(obj) for obj in exc.protected_objects
                            ]
                        },
                    )
                )
                raise MergeBlockedError(result) from exc

        if post_delete_updates:
            for update in post_delete_updates:
                setattr(target, update.attr_name, update.new_value)
            target.save(
                update_fields=sorted({update.field for update in post_delete_updates}),
                using=using,
            )

    def _model_for_label(self, label: str) -> type[models.Model]:
        from django.apps import apps

        return apps.get_model(label)
