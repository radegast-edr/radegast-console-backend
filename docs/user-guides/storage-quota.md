# Storage Quota and Space Usage

## Overview

Radegast EDR tracks how much storage your endpoints, device groups, and teams consume and lets you monitor and manage storage quotas directly in the console. When a device, device group, or user account exceeds its storage limit, the oldest telemetry logs are automatically removed in the background so your environment stays within quota.

---

## How Storage Usage Is Calculated

Storage consumption is aggregated across devices, device groups, teams, and user accounts with automatic deduplication:

```
[ Individual Devices ]
        │
        ▼ (Sum of assigned devices)
[ Device Groups ]
        │
        ▼ (Aggregated across groups in team hierarchy)
[ Teams (Root Only) ]  <─── (Managed sub-teams roll up to Managing Team)
        │
        ▼ (Aggregated across qualifying root teams)
[ Your User Quota ]
```

### 1. Device Space Usage

Each endpoint tracks the storage consumed by its telemetry logs and alert events.

### 2. Device Group Space Usage

A device group's space usage is the sum of storage consumed by all active devices assigned to that group:

- **Example**: If Group A contains Device 1 (100 MB) and Device 2 (200 MB), Group A uses **300 MB**.

### 3. Team Space Usage and Hierarchy Rollup

Teams control access to device groups. When teams are organized in a management hierarchy:

- **Root Teams**: Storage is counted on root teams (`admin=write` with no parent managing team).
- **Managed Sub-Teams**: If a team has a parent managing team, its own reported space usage is **0 B** (displayed as `-` in the console), and all of its endpoints roll up into the parent managing team.
- **Device Deduplication**: If a device belongs to multiple groups linked to the same team, it is counted only once.

### 4. Your Personal Storage Usage

Your personal quota usage reflects the total storage across all unique endpoints in **qualifying root teams** you belong to (`admin=write` and no parent managing team), including any sub-teams those root teams manage:

- **Root Team Members**: All unique devices in your root teams (and their managed child teams) count toward your personal storage quota.
- **Delegated Admins (Managed Teams Only)**: If you only belong to a managed child team or a team without administrative write access, those devices count toward the parent team's members rather than your personal quota (**0 B** against your quota).

#### Example

1. **Root Team ("Security Operations HQ")** (`admin=write`, no managing team) includes Alice.
2. **Child Team ("Engineering Admin")** (`admin=write`, managed by Security Operations HQ) includes Bob and owns "Engineering Workstations" (10 GB total).

- **Alice** sees **10 GB** counted against her personal storage quota.
- **Bob** retains administrative control over Engineering Workstations while incurring **0 B** against his personal storage quota.

---

## Understanding Storage Quotas

Three quota levels keep storage usage bounded:

- **User Quota**: Limits the total storage across all unique devices in your qualifying root teams. If your platform uses a default user quota, it applies automatically unless an administrator assigns a custom limit (or Unlimited) to your account.
- **Group Overall Quota**: Limits the combined storage used by all devices inside a specific device group.
- **Per-Device Quota**: Limits the storage used by each individual device in a device group. Every device inside the group shares the same per-device limit.

### Multiple Groups on a Single Device

If a device belongs to multiple device groups with different per-device quotas, the **smallest finite quota** applies to that device.

- **Example**: If a device is in Group A (per-device quota: **1 GB**) and Group B (per-device quota: **250 MB**), the device's effective quota is **250 MB**. If Group B is set to **Unlimited**, the effective quota remains **1 GB** from Group A.

### Quota Options

When configuring a quota in the console, you can choose between:

- **Default (`<value>`)**: Inherits the platform's default quota (for example, `Default (Unlimited)` or `Default (500 MB)`).
- **Unlimited**: Explicitly removes the storage limit for that user or group, even if a platform default is set.
- **Custom Limit**: Sets a specific limit in **MB** or **GB**.

---

## Automatic Cleanup When Over Quota

Storage quotas are checked automatically in the background (every 15 minutes by default). When any limit is exceeded, Radegast EDR deletes the **oldest logs first** until storage usage is restored within the quota:

1. **Per-Device Quota Exceeded**: Deletes the oldest logs on that device until its space used is at or below its effective per-device quota.
2. **Group Overall Quota Exceeded**: Deletes the oldest logs chronologically across the devices in that group until the group's total usage is within its overall quota.
3. **User Quota Exceeded**: Deletes the oldest logs chronologically across the unique devices under your qualifying root teams until your total usage is within your user quota.

Only the oldest logs needed to free the excess space are removed; newer logs and devices outside the overflowing scope are unaffected.

---

## View and Configure Quotas in the Console

You can monitor storage usage and manage group quotas across the console:

1. **User Settings (`/settings`)**:
   - The **Storage Quota & Account** card displays your current **Space Used** alongside your active user quota and a usage progress bar.
2. **Device Groups (`/groups` and `/groups/<id>`)**:
   - The groups table shows **Space Used**, **Group Quota**, and **Per-Device Quota** for each group.
   - On a group's details page, the header and **Storage Quotas** card show the current overall and per-device quotas, and the devices table shows each device's usage against its effective quota.
   - If you have group administration permissions (`admin=write` on a team managing the group), click **Configure Quotas** in the **Storage Quotas** card to update the **Group Overall Quota** and **Per-Device Quota**.
3. **Devices (`/devices` and `/devices/<id>`)**:
   - Displays each device's **Space Used** alongside its effective per-device quota.
4. **Dashboard & Teams (`/`, `/teams`)**:
   - Displays space usage summaries by device group and qualifying root team.
