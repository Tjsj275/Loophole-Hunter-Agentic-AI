---
doc_id: API-R
title: Refund API Specification
version: 2.4
doc_type: spec
owner: EMP-26
effective_from: 2026-03-15
supersedes: null
superseded_by: null
---

# Refund API Specification (refund-service 2.4)

Voltaro Electronics Pvt Ltd · Owner: refund-service engineering

## 1. Endpoints

§1 `POST /v1/refunds` creates a refund request on behalf of a customer. `POST /v1/refunds/{id}/approve` records a refund manager's decision on an assisted refund. Both endpoints return JSON and are called by the customer app and the back-office tool.

## 2. Requests

§2.1 Clients must send an Idempotency-Key header with every POST /v1/refunds request. The service guarantees that each key is processed at most once per customer.

§2.2 `amount` is a decimal string in rupees with at most two decimal places.

§2.3 A request also carries `order_id`, `destination` (`original` or `other_account`) and `channel` (`self_service` or `assisted`).

## 3. Error codes

§3 Error codes returned by `POST /v1/refunds`:

| Code | Meaning |
|---|---|
| `ORDER_NOT_FOUND` | The order does not exist or does not belong to this customer. |
| `ORDER_NOT_ELIGIBLE` | The order has not been delivered. |
| `INVALID_AMOUNT` | The amount is not a positive decimal with at most two decimal places. |
| `EXCEEDS_AMOUNT_PAID` | The requested amount is more than the amount paid for the order. |
| `CHARGEBACK_RESOLVED_FOR_CUSTOMER` | A chargeback on this order was resolved in the customer's favour. |
| `EXCEEDS_SELF_SERVICE_LIMIT` | The requested amount exceeds the self-service refund limit (SELF_SERVICE_REFUND_MAX). |
| `OUTSIDE_REFUND_WINDOW` | The request was raised after the refund window closed. |
| `DESTINATION_NOT_ALLOWED` | Refunds can only be paid to the original payment method. |
| `REQUIRES_ASSISTED_REFUND` | The request needs a refund manager; raise it as an assisted refund. |
| `CHARGEBACK_OPEN` | A chargeback on this order is open. |
| `GATEWAY_TIMEOUT` | HTTP 504: The refund may still have been created. Clients may safely retry with the same Idempotency-Key. |
