---
doc_id: PSG
title: Procurement System Guide
version: 1.7
doc_type: spec
owner: EMP-27
effective_from: 2026-04-01
supersedes: null
superseded_by: null
---

# Procurement System Guide (procurement-service 1.7)

Voltaro Electronics Pvt Ltd · Owner: procurement-service engineering

## 1. Overview

§1 The procurement system records purchase orders (POs), routes them for approval and pays vendor invoices against approved POs. Staff raise POs in the purchasing portal; approvers act from their approval inbox; vendors submit invoices through the vendor portal.

## 2. Approval routing

§2 L1 approval is routed to the requester's team lead. POs with an amount at or above SECOND_APPROVAL_THRESHOLD are also routed to the department head (L2).

## 3. Delegation

§3 When a delegate approves, the system records the designated approver and the delegate as the acting user.

## 4. Segregation of duties

§4 The system prevents requesters from approving their own purchase orders.

## 5. Duplicate invoices

§5 Duplicate invoices are rejected.

## 6. Invoice limits

§6 An invoice is rejected if it would take the total invoiced against the PO above the PO amount.
