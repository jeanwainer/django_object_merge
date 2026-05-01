# django_object_merge

Policy-driven Django model instance merging.

`django_object_merge` provides a reusable merge engine for consolidating two saved
Django model instances of the same model. It is designed for duplicate cleanup
workflows such as merging duplicate customers, clients, products, accounts, or
other domain records while preserving related data.

The package intentionally separates generic merge mechanics from application
policy. The engine knows how to inspect Django model metadata, build a dry-run
plan, detect unsafe relationship conflicts, and execute a merge transactionally.
Your project decides which fields and relationships are safe to merge, how values
should be normalized, how special conflicts are resolved, and how audit logging
or domain recalculation should happen.

## Quick Start

The smallest useful call uses the default policy:

```pycon
>>> from pprint import pprint
>>> from objectmerge import ObjectMerger
>>> from customers.models import Customer
>>>
>>> # Given:
>>> # target(pk=1, name="", email="alice@example.com")
>>> # source(pk=2, name="Alice", email="alice.old@example.com")
>>> # Order(pk=10, customer=source)
>>> result = ObjectMerger().merge_by_pk(
...     model=Customer,
...     target_pk=1,
...     source_pk=2,
...     commit=False,
... )
>>> pprint(result.as_dict(), sort_dicts=False)
{'target_object': 'customers.Customer:1',
 'source_object': 'customers.Customer:2',
 'commit_requested': False,
 'committed': False,
 'can_commit': True,
 'field_updates': [{'field': 'name',
                    'old_value': '',
                    'new_value': 'Alice'}],
 'relation_updates': [{'resource': 'sales.Order.customer',
                       'relation_name': 'orders',
                       'model_label': 'sales.Order',
                       'field_name': 'customer',
                       'strategy': 'bulk_update',
                       'count': 1,
                       'source_pks': [10],
                       'details': {}}],
 'deletions': ['customers.Customer:2'],
 'conflicts': [{'resource': 'customers.Customer.email',
                'reason': 'field_conflict',
                'target_value': 'alice@example.com',
                'source_value': 'alice.old@example.com',
                'target_object': 'customers.Customer:1',
                'source_object': 'customers.Customer:2',
                'details': {}}],
 'blocking_errors': []}
```

### With A Small Policy

Most production use should add a model-specific policy:

```pycon
>>> from pprint import pprint
>>> from objectmerge import MergePolicy, ObjectMerger
>>> from customers.models import Customer
>>>
>>> def normalize_email(value):
...     return value.strip().lower() if isinstance(value, str) else value
...
>>> policy = MergePolicy(
...     exclude_fields={"created_at", "updated_at"},
...     exclude_relationships={"audit_events"},
...     field_normalizers={"email": normalize_email},
... )
>>>
>>> # Given:
>>> # target(pk=1, email="Alice@Example.com")
>>> # source(pk=2, email="alice@example.com")
>>> result = ObjectMerger(policy=policy).merge_by_pk(
...     model=Customer,
...     target_pk=1,
...     source_pk=2,
...     commit=False,
... )
>>> pprint(result.as_dict(), sort_dicts=False)
{'target_object': 'customers.Customer:1',
 'source_object': 'customers.Customer:2',
 'commit_requested': False,
 'committed': False,
 'can_commit': True,
 'field_updates': [],
 'relation_updates': [],
 'deletions': ['customers.Customer:2'],
 'conflicts': [],
 'blocking_errors': []}
```

## Features

- Merge two saved instances of the same Django model.
- Run in dry-run mode with `commit=False` to inspect the full execution plan.
- Commit safely with `commit=True` inside a database transaction.
- Lock target/source rows with `select_for_update()` during committed merges.
- Fill empty target fields from non-empty source fields.
- Keep target values when both objects contain conflicting valid data.
- Report scalar data conflicts without blocking the merge.
- Move reverse foreign-key and source-only one-to-one relationships.
- Block unsafe one-to-one conflicts by default.
- Detect uniqueness collisions before re-pointing reverse relationships.
- Union simple auto-created many-to-many tables.
- Avoid blind merging of explicit `through=` many-to-many models.
- Configure field and relationship include/exclude policies.
- Configure per-field normalizers for comparison.
- Configure per-field handlers for custom field merge logic.
- Configure per-relationship handlers for custom relation merge logic.
- Optionally validate the planned target object with `full_clean()`.
- Optionally raise an exception when a merge is blocked.
- Expose structured result objects for API, admin, CLI, or audit logging.

## Installation

Install from a local checkout:

```bash
pip install -e /path/to/django_object_merge
```

The package distribution name is:

```bash
django-object-merge
```

The Python import package is:

```python
import objectmerge
```

## Requirements

- Python 3.10+
- Django 4.2+

The package depends only on Django and the Python standard library.

## Core Concepts

### Target And Source

A merge always has two objects:

- `target`: the object that survives.
- `source`: the duplicate object that is consolidated into the target.

Both must:

- be saved Django model instances
- have primary keys
- be instances of the same concrete Django model
- be different rows

By default, the source object is deleted after fields and relationships are
merged.

### Policy-Driven Behavior

The engine is intentionally conservative. It can inspect the ORM generically, but
your application should still configure merge policy per domain model.

For example, a client merge might allow profile fields and class history to move,
but block auth identity conflicts. A product merge might allow category or stock
movement reassignment, but block provider SKU conflicts. Those choices belong in
your project policy.

### Dry-Run Planning

`commit=False` is a first-class mode. It builds the same plan a committed merge
would use, but writes nothing.

Dry-run results include:

- field updates that would be applied
- scalar data conflicts
- relationship updates that would be executed
- source deletions that would happen
- blocking errors that prevent commit

Use dry-run mode for admin previews, API confirmation steps, management commands,
and tests.

### Conflicts Versus Blocking Errors

The result distinguishes two kinds of issues:

- `conflicts`: non-blocking data discrepancies. The target value is kept and the
  discrepancy is reported.
- `blocking_errors`: unsafe or ambiguous conditions. The merge will not commit
  unless a custom policy handler resolves them.

Examples of non-blocking conflicts:

- target email is `alice@example.com`
- source email is `alice.old@example.com`
- both are valid and different
- target email is kept
- conflict is returned in the result

Examples of blocking errors:

- both objects have a reverse one-to-one related row
- moving source relations would violate a unique constraint
- deleting the source would cascade/delete excluded source relationships
- optional target validation fails

## Quick Start

```python
from objectmerge import MergePolicy, ObjectMerger
from customers.models import Customer

target = Customer.objects.get(pk=1)
source = Customer.objects.get(pk=2)

policy = MergePolicy(
    exclude_fields={"created_at", "updated_at", "user"},
    exclude_relationships={"audit_events"},
)

result = ObjectMerger(policy=policy).merge(
    target=target,
    source=source,
    commit=False,
)

if result.can_commit:
    result = ObjectMerger(policy=policy).merge_by_pk(
        model=Customer,
        target_pk=target.pk,
        source_pk=source.pk,
        commit=True,
    )
```

## Recommended Usage Pattern

For production code, prefer a domain-specific wrapper around the generic engine.

```python
from objectmerge import MergePolicy, ObjectMerger
from customers.models import Customer


def build_customer_merge_policy(*, actor=None):
    def after_merge(result, target, source):
        CustomerAuditLog.objects.create(
            actor=actor,
            target=target,
            action="customer_merged",
            metadata=result.as_dict(),
        )
        recalculate_customer_status(target)

    return MergePolicy(
        exclude_fields={"created_at", "updated_at", "user"},
        exclude_relationships={"audit_events"},
        field_normalizers={
            "email": lambda value: value.strip().lower() if value else value,
        },
        after_merge=after_merge,
    )


def merge_customers(*, target_pk, source_pk, actor=None, commit=False):
    policy = build_customer_merge_policy(actor=actor)
    return ObjectMerger(policy=policy).merge_by_pk(
        model=Customer,
        target_pk=target_pk,
        source_pk=source_pk,
        commit=commit,
    )
```

This keeps the generic package reusable and puts audit logging, permissions, and
business recalculation in the consuming application.

## Field Merge Rules

For direct concrete model fields, the default behavior is:

| Target value | Source value | Result |
| --- | --- | --- |
| empty | non-empty | copy source value to target |
| non-empty | empty | keep target |
| empty | empty | keep target |
| equal after normalization | equal after normalization | keep target |
| valid and different | valid and different | keep target and report conflict |

The exact empty values are:

```python
None
""
[]
{}
```

Other falsey values are valid data, not empty data:

```python
False
0
Decimal("0")
date.min
```

Primary keys, auto-created fields, `auto_now`, and `auto_now_add` fields are
always skipped by default.

## Relationship Merge Rules

### Reverse Foreign Keys

Reverse foreign-key rows are bulk-updated from source to target:

```python
Order.objects.filter(customer=source).update(customer=target)
```

Before planning that update, the engine checks uniqueness constraints involving
the relation field. If moving rows would collide with target rows, the merge is
blocked unless a custom relation handler resolves the conflict.

### Reverse One-To-One

Default behavior:

| Target relation | Source relation | Result |
| --- | --- | --- |
| missing | missing | no action |
| exists | missing | no action |
| missing | exists | move source relation to target |
| exists | exists | blocking error |

### Many-To-Many

Auto-created many-to-many tables are unioned from source into target.

Explicit `through=` many-to-many models are not blindly unioned because through
rows often contain business data. Treat those as normal related models and add
custom relation handlers when needed.

### Excluded Relationships

If `delete_source=True`, excluded source relationships can block deletion.

This protects against data loss. If a source object still has excluded related
rows, deleting the source might cascade, null, or protect those rows depending on
the model definitions. The engine reports `excluded_relation_has_source_rows`
unless you explicitly opt out:

```python
MergePolicy(
    exclude_relationships={"audit_events"},
    allow_source_delete_with_excluded_relationships=True,
)
```

Use that option only when the excluded relation is known to be harmless or is
handled elsewhere.

## API Reference

### `ObjectMerger`

```python
ObjectMerger(policy=None)
```

The main merge engine.

#### `merge()`

```python
result = ObjectMerger(policy=policy).merge(
    target=target,
    source=source,
    commit=False,
    raise_on_blocked=False,
)
```

Accepts model instances. With `commit=False`, it builds a plan only. With
`commit=True`, it delegates to `merge_by_pk()` so the objects can be reloaded and
locked before writing.

#### `merge_by_pk()`

```python
result = ObjectMerger(policy=policy).merge_by_pk(
    model=Customer,
    target_pk=1,
    source_pk=2,
    commit=True,
    using=None,
    raise_on_blocked=False,
)
```

Accepts a model class and primary keys. This is the recommended production entry
point for committed merges because it reloads target/source rows inside the
transaction.

Parameters:

- `model`: Django model class.
- `target_pk`: primary key of the surviving row.
- `source_pk`: primary key of the duplicate row.
- `commit`: write changes when `True`; plan only when `False`.
- `using`: optional database alias.
- `raise_on_blocked`: raise `MergeBlockedError` instead of returning a blocked
  result.

### `MergePolicy`

```python
MergePolicy(
    include_fields=None,
    exclude_fields=set(),
    include_relationships=None,
    exclude_relationships=set(),
    field_normalizers={},
    field_handlers={},
    relation_handlers={},
    ignored_related_models=set(),
    validate_target=False,
    validation_exclude_fields=set(),
    delete_source=True,
    allow_source_delete_with_excluded_relationships=False,
    after_merge=None,
)
```

Configuration object for merge behavior.

#### `include_fields`

Optional set of direct concrete field names to merge. When provided, only those
fields are considered.

```python
MergePolicy(include_fields={"name", "email", "phone_number"})
```

#### `exclude_fields`

Set of direct concrete field names to skip when `include_fields` is not provided.

```python
MergePolicy(exclude_fields={"created_at", "updated_at", "user"})
```

#### `include_relationships`

Optional set of relationship keys to merge. When provided, only matching
relationships are considered.

Relationship keys may be:

- reverse relation name, such as `"orders"`
- accessor name, such as `"order_set"`
- related model and field, such as `"sales.Order.customer"`
- lower-case model label and field, such as `"sales.order.customer"`

```python
MergePolicy(include_relationships={"orders", "profile"})
```

#### `exclude_relationships`

Set of relationship keys to skip when `include_relationships` is not provided.

```python
MergePolicy(exclude_relationships={"audit_events"})
```

#### `field_normalizers`

Mapping of field name to callable used before equality comparison.

Normalizers are for comparison only. They do not rewrite stored values unless a
custom field handler does so.

```python
def normalize_email(value):
    return value.strip().lower() if isinstance(value, str) else value


policy = MergePolicy(
    field_normalizers={
        "email": normalize_email,
    }
)
```

#### `field_handlers`

Mapping of field name to custom merge handler.

A handler receives `FieldMergeContext` and returns `FieldMergeDecision`.

Use field handlers when default scalar behavior is too simple, such as merging
JSON dictionaries or treating a field conflict as blocking.

```python
from objectmerge import FieldMergeDecision, KEEP_TARGET, MergeIssue


def merge_metadata(context):
    target_value = context.target_value or {}
    source_value = context.source_value or {}

    if not isinstance(target_value, dict) or not isinstance(source_value, dict):
        return FieldMergeDecision(
            value=KEEP_TARGET,
            blocking_errors=[
                MergeIssue(
                    resource=f"{context.target._meta.label}.{context.field.name}",
                    reason="metadata_not_mergeable",
                    target_value=context.target_value,
                    source_value=context.source_value,
                )
            ],
        )

    merged = {**source_value, **target_value}
    return FieldMergeDecision(value=merged)


policy = MergePolicy(field_handlers={"metadata": merge_metadata})
```

#### `relation_handlers`

Mapping of relationship key to custom relation handler.

A handler receives `RelationMergeContext` and returns one of:

- `RelationMergeDecision`
- `RelationUpdate`
- `None`

Use relation handlers when default behavior should be replaced by domain-specific
logic, such as deduplicating relation rows, merging related profiles, or blocking
based on business state.

```python
from objectmerge import RelationMergeDecision, RelationUpdate


def merge_tags(context):
    source_tags = list(context.source.tags.values_list("pk", flat=True))
    if not source_tags:
        return RelationMergeDecision()

    if context.commit:
        context.target.tags.add(*source_tags)
        context.source.tags.clear()
        return RelationMergeDecision()

    return RelationMergeDecision(
        updates=[
            RelationUpdate(
                resource="catalog.Product.tags",
                relation_name="tags",
                model_label="catalog.Tag",
                field_name="tags",
                strategy="custom",
                count=len(source_tags),
                source_pks=tuple(source_tags),
            )
        ]
    )
```

Custom relation handlers must honor `context.commit`:

- when `False`, return the plan and do not write
- when `True`, execute writes inside the engine transaction

#### `ignored_related_models`

Set of related model classes ignored during reverse relationship traversal.

This is useful for audit-event models or framework internals.

```python
MergePolicy(ignored_related_models={AuditEvent})
```

#### `validate_target`

When `True`, the engine applies planned field updates to a copy of the target and
calls `full_clean()`. Validation errors become blocking errors.

Default is `False` because legacy production rows often fail modern validation
for reasons unrelated to the merge.

```python
MergePolicy(validate_target=True)
```

#### `validation_exclude_fields`

Fields excluded from `full_clean()` when `validate_target=True`.

```python
MergePolicy(
    validate_target=True,
    validation_exclude_fields={"legacy_code"},
)
```

#### `delete_source`

When `True`, the source object is deleted after successful merge execution.

```python
MergePolicy(delete_source=True)
```

Set to `False` for soft-delete or tombstone workflows, then use `after_merge` or
a custom wrapper to mark the source row as merged.

#### `allow_source_delete_with_excluded_relationships`

When `False`, excluded relationships with source rows block source deletion.

Set this to `True` only when your project has another safe path for those related
rows.

#### `after_merge`

Callable executed after the merge plan is executed and before the transaction
commits.

Signature:

```python
def after_merge(result, target, source):
    ...
```

Use it for:

- audit logging
- status recalculation
- denormalized projections
- search indexing enqueue operations
- domain events

If your follow-up must run only after the database transaction commits, use
Django's `transaction.on_commit()` inside the hook.

```python
from django.db import transaction


def after_merge(result, target, source):
    transaction.on_commit(lambda: enqueue_reindex_customer(target.pk))
```

### `MergeResult`

Structured result returned by every merge call.

Important attributes:

- `target_object`: label for the target object, such as `"customers.Customer:1"`.
- `source_object`: label for the source object.
- `commit_requested`: whether the caller requested commit.
- `committed`: whether writes were actually committed by the engine.
- `field_updates`: list of `FieldUpdate`.
- `relation_updates`: list of `RelationUpdate`.
- `deletions`: labels for objects planned for deletion.
- `conflicts`: non-blocking `MergeIssue` entries.
- `blocking_errors`: blocking `MergeIssue` entries.
- `can_commit`: `True` when there are no blocking errors.

Serialize a result:

```python
payload = result.as_dict()
```

Example result shape:

```python
{
    "target_object": "customers.Customer:1",
    "source_object": "customers.Customer:2",
    "commit_requested": False,
    "committed": False,
    "can_commit": True,
    "field_updates": [
        {
            "field": "phone_number",
            "old_value": None,
            "new_value": "+5511999999999",
        }
    ],
    "relation_updates": [
        {
            "resource": "sales.Order.customer",
            "relation_name": "orders",
            "model_label": "sales.Order",
            "field_name": "customer",
            "strategy": "bulk_update",
            "count": 3,
            "source_pks": [10, 11, 12],
            "details": {},
        }
    ],
    "deletions": ["customers.Customer:2"],
    "conflicts": [],
    "blocking_errors": [],
}
```

### `MergeIssue`

Represents either a non-blocking conflict or a blocking error.

Attributes:

- `resource`: field or relation identifier.
- `reason`: machine-readable reason code.
- `target_value`: target-side value when relevant.
- `source_value`: source-side value when relevant.
- `target_object`: target object label.
- `source_object`: source object label.
- `details`: additional structured metadata.

Common reason codes:

- `field_conflict`
- `one_to_one_relation_conflict`
- `unique_relation_conflict`
- `source_unique_field_conflict`
- `source_unique_relation_conflict`
- `excluded_relation_has_source_rows`
- `target_validation_failed`
- `source_delete_protected`

### `MergeBlockedError`

Raised only when `raise_on_blocked=True`, or when a protection error is
encountered during source deletion.

```python
from objectmerge import MergeBlockedError

try:
    result = ObjectMerger(policy=policy).merge_by_pk(
        model=Customer,
        target_pk=1,
        source_pk=2,
        commit=True,
        raise_on_blocked=True,
    )
except MergeBlockedError as exc:
    result = exc.result
```

## Examples

### Admin Preview Then Commit

```python
def preview_merge(request, target_id, source_id):
    policy = build_customer_merge_policy(actor=request.user)
    result = ObjectMerger(policy=policy).merge_by_pk(
        model=Customer,
        target_pk=target_id,
        source_pk=source_id,
        commit=False,
    )
    return JsonResponse(result.as_dict())


def commit_merge(request, target_id, source_id):
    policy = build_customer_merge_policy(actor=request.user)
    result = ObjectMerger(policy=policy).merge_by_pk(
        model=Customer,
        target_pk=target_id,
        source_pk=source_id,
        commit=True,
    )
    status = 200 if result.committed else 409
    return JsonResponse(result.as_dict(), status=status)
```

### Treat A Field Conflict As Blocking

```python
from objectmerge import FieldMergeDecision, KEEP_TARGET, MergeIssue


def block_tax_id_conflict(context):
    if context.normalized_target_value == context.normalized_source_value:
        return FieldMergeDecision(value=KEEP_TARGET)

    if context.target_value and context.source_value:
        return FieldMergeDecision(
            value=KEEP_TARGET,
            blocking_errors=[
                MergeIssue(
                    resource=f"{context.target._meta.label}.{context.field.name}",
                    reason="tax_id_conflict",
                    target_value=context.target_value,
                    source_value=context.source_value,
                )
            ],
        )

    if context.source_value and not context.target_value:
        return FieldMergeDecision(value=context.source_value)

    return FieldMergeDecision(value=KEEP_TARGET)


policy = MergePolicy(field_handlers={"tax_id": block_tax_id_conflict})
```

### Merge JSON Metadata

```python
from objectmerge import FieldMergeDecision, KEEP_TARGET, MergeIssue


def merge_profile_data(context):
    target_data = context.target_value or {}
    source_data = context.source_value or {}

    if not isinstance(target_data, dict) or not isinstance(source_data, dict):
        return FieldMergeDecision(
            value=KEEP_TARGET,
            blocking_errors=[
                MergeIssue(
                    resource=f"{context.target._meta.label}.{context.field.name}",
                    reason="json_type_conflict",
                    target_value=context.target_value,
                    source_value=context.source_value,
                )
            ],
        )

    return FieldMergeDecision(value={**source_data, **target_data})


policy = MergePolicy(field_handlers={"profile_data": merge_profile_data})
```

### Soft-Delete The Source

```python
def after_merge(result, target, source):
    source.merged_into = target
    source.is_active = False
    source.save(update_fields=["merged_into", "is_active"])


policy = MergePolicy(
    delete_source=False,
    after_merge=after_merge,
)
```

### Multi-Database Merge

```python
result = ObjectMerger(policy=policy).merge_by_pk(
    model=Customer,
    target_pk=1,
    source_pk=2,
    using="default",
    commit=True,
)
```

The engine does not merge objects across databases.

## Safety Notes

### Prefer `merge_by_pk()` For Writes

Use `merge_by_pk()` for committed merges. It reloads target/source rows inside a
transaction and locks them before planning.

```python
ObjectMerger(policy=policy).merge_by_pk(
    model=Customer,
    target_pk=target_id,
    source_pk=source_id,
    commit=True,
)
```

`merge(target=..., source=..., commit=True)` is supported for convenience, but it
delegates to `merge_by_pk()`.

### Review `on_delete` Semantics

The engine moves relationships before source deletion. Still, excluded
relationships, ignored related models, or custom handlers can leave source
relationships behind. Make sure your policies account for each model's
`on_delete` behavior.

### Be Careful With Bulk Updates

Reverse foreign keys are moved with bulk `update()`. This is intentional for data
maintenance workflows, but it means per-row `save()` methods and model signals are
not called for those related rows.

Put required recalculation in `after_merge` or custom relation handlers.

### Unique Constraints Are Conservative

If a reverse relation has a unique constraint involving the moved foreign key,
the engine blocks on detected collisions. Add a relation handler only when your
domain can safely merge or delete duplicate related rows.

Direct field updates that copy a source-owned unique value are saved after source
deletion. If `delete_source=False`, those updates are blocked with
`source_unique_field_conflict` because the source row keeps owning the unique
value.

### Audit Logging Is Application-Specific

The package does not ship an audit log model and does not assume one exists. Use
`after_merge` or your service wrapper to write durable audit events.

## Testing Recommendations

For each model-specific merge policy, test at least:

- dry-run writes nothing
- empty target fields are filled from source fields
- valid scalar conflicts are reported and do not block
- reverse foreign-key rows move to target
- source-only one-to-one rows move to target
- dual one-to-one rows block
- uniqueness collisions block
- excluded source relationships block deletion, if applicable
- custom field handlers behave in dry-run and commit mode
- custom relation handlers behave in dry-run and commit mode
- audit logging or domain recalculation runs after commit

Example:

```python
def test_customer_merge_blocks_duplicate_profile(customer_factory):
    target = customer_factory()
    source = customer_factory()
    CustomerProfile.objects.create(customer=target)
    CustomerProfile.objects.create(customer=source)

    result = ObjectMerger(policy=customer_policy()).merge_by_pk(
        model=Customer,
        target_pk=target.pk,
        source_pk=source.pk,
        commit=True,
    )

    assert result.committed is False
    assert result.blocking_errors[0].reason == "one_to_one_relation_conflict"
```

## Project Status

Current version: `0.1.0`

This is an early reusable extraction. The public API is intentionally small and
centered on:

- `MergePolicy`
- `ObjectMerger`
- `MergeResult`
- `MergeIssue`
- handler context and decision dataclasses

Before publishing broadly, consider adding:

- package tests independent of any host Django project
- CI matrix for supported Django/Python versions
- type-checking
- changelog
- license file
- formal semantic versioning policy

## License

No license has been declared yet. Add a license before distributing this package
outside your organization.
