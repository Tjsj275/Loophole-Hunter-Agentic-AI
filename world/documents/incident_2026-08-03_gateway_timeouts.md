---
doc_id: IR-0803
title: Incident Report - Payment Gateway Timeouts
version: 1
doc_type: record
owner: EMP-25
effective_from: 2026-08-03
supersedes: null
superseded_by: null
---

# Incident Report, 3 August 2026: Payment Gateway Timeouts

Voltaro Electronics Pvt Ltd · Recorded by: IT department head

## 1. Summary

§1 Between 14:05 and 14:40 IST on 3 August 2026 payment-gateway latency rose to 5–9 seconds, above the refund service timeout of 3,000 ms. The customer portal automatically retried timed-out refund requests once. Possible duplicate refunds are to be reconciled by Finance (open action).

## 2. Resolution

§2 The payment gateway provider restored normal latency at 14:40 IST. No further timeouts were seen that day.
