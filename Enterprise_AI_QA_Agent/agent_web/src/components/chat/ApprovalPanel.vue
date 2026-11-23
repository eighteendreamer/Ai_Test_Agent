<script setup lang="ts">
import { computed, ref } from "vue";
import { t } from "../../services/i18n";
import { useSessionStore } from "../../stores/session";
import type { FrameworkApprovalProgress } from "../../types";
import ApprovalDecisionCard from "./ApprovalDecisionCard.vue";

const sessionStore = useSessionStore();
const progress = computed(() => (sessionStore.session?.framework_approval_progress || [])
  .filter((item) => item.phase !== "awaiting_decision"));
const observerToolJobIds = ref<Record<string, string>>({});
const observationSaving = ref<Record<string, boolean>>({});
const observationErrors = ref<Record<string, string>>({});

function progressLabel(item: FrameworkApprovalProgress) {
  const state = item.phase === "applied" && item.outcome && item.outcome !== "tool_result"
    ? item.outcome : item.phase;
  return t(`approvalPanel.progress_${state}`);
}

function observationLabel(item: FrameworkApprovalProgress) {
  return t(item.phase === "recovery_required"
    ? "approvalPanel.observation_reconciliation_required"
    : "approvalPanel.observation_non_authoritative");
}

function canLinkTargetObservation(item: FrameworkApprovalProgress) {
  return item.tool_key === "api-test-runner" && item.decision === "approved" && item.phase === "recovery_required"
    && !(item.effect_observations?.length);
}

async function recordTargetObservation(item: FrameworkApprovalProgress) {
  const approvalId = item.approval_id;
  const observerToolJobId = String(observerToolJobIds.value[approvalId] || "").trim();
  if (!observerToolJobId || observationSaving.value[approvalId]) return;
  observationSaving.value = { ...observationSaving.value, [approvalId]: true };
  observationErrors.value = { ...observationErrors.value, [approvalId]: "" };
  try {
    const recorded = await sessionStore.recordFrameworkApprovalTargetObservation(approvalId, observerToolJobId);
    if (recorded) {
      observerToolJobIds.value = { ...observerToolJobIds.value, [approvalId]: "" };
    } else {
      observationErrors.value = { ...observationErrors.value,
        [approvalId]: sessionStore.error || t("approvalPanel.observation_record_failed") };
    }
  } finally {
    observationSaving.value = { ...observationSaving.value, [approvalId]: false };
  }
}
</script>

<template>
  <section v-if="sessionStore.pendingApprovals.length || progress.length" class="approval-panel" aria-live="polite">
    <ApprovalDecisionCard v-for="approval in sessionStore.pendingApprovals" :key="approval.id" :approval="approval" />
    <article v-for="item in progress" :key="item.approval_id" class="approval-progress-card">
      <strong>{{ item.tool_name }}</strong>
      <span>{{ item.decision === "pending" ? t("approvalPanel.pending") : t(`approvalPanel.decision_${item.decision}`) }}</span>
      <p>{{ progressLabel(item) }}</p>
      <div v-for="observation in item.effect_observations || []" :key="observation.observer_tool_job_id"
        class="approval-effect-observation" role="note">
        <span>{{ observationLabel(item) }}</span>
        <small>{{ observation.observer_tool_job_id }}</small>
      </div>
      <form v-if="canLinkTargetObservation(item)" class="approval-observation-form"
        @submit.prevent="recordTargetObservation(item)">
        <label :for="`target-observation-${item.approval_id}`">
          {{ t("approvalPanel.observation_job_id_label") }}
        </label>
        <input :id="`target-observation-${item.approval_id}`" v-model="observerToolJobIds[item.approval_id]"
          name="observerToolJobId" type="text" autocomplete="off"
          :placeholder="t('approvalPanel.observation_job_id_placeholder')"
          :disabled="observationSaving[item.approval_id]" />
        <p>{{ t("approvalPanel.observation_registration_hint") }}</p>
        <button type="submit" :disabled="!String(observerToolJobIds[item.approval_id] || '').trim() || observationSaving[item.approval_id]">
          {{ observationSaving[item.approval_id]
            ? t("approvalPanel.observation_recording") : t("approvalPanel.observation_record") }}
        </button>
        <p v-if="observationErrors[item.approval_id]" class="approval-observation-error" role="alert">
          {{ observationErrors[item.approval_id] }}
        </p>
      </form>
    </article>
  </section>
</template>

<style scoped>
.approval-panel {
  flex-direction: column;
  gap: 8px;
  overflow-y: auto;
}
.approval-panel :deep(.approval-sidecard) {
  flex-shrink: 0;
}
.approval-progress-card {
  flex-shrink: 0;
  padding: 12px;
  border: 1px solid var(--border-color, #d1d5db);
  border-radius: 12px;
  background: var(--bg-surface, #fff);
  font-size: 12px;
  overflow-wrap: anywhere;
}
.approval-progress-card strong, .approval-progress-card span {
  display: block;
}
.approval-progress-card p {
  margin: 6px 0 0;
}
.approval-effect-observation {
  margin-top: 8px;
  padding: 8px;
  border-radius: 8px;
  background: var(--bg-subtle, #f3f4f6);
  overflow-wrap: anywhere;
}
.approval-effect-observation span, .approval-effect-observation small {
  display: block;
}
.approval-effect-observation small {
  margin-top: 4px;
  color: var(--text-muted, #6b7280);
}
.approval-observation-form {
  display: grid;
  gap: 6px;
  margin-top: 10px;
}
.approval-observation-form input {
  min-width: 0;
  padding: 7px 9px;
  border: 1px solid var(--border-color, #d1d5db);
  border-radius: 7px;
  color: var(--text-primary, #111827);
  background: var(--bg-surface, #fff);
}
.approval-observation-form p {
  margin: 0;
  color: var(--text-muted, #6b7280);
}
.approval-observation-form button {
  justify-self: start;
}
.approval-observation-error {
  color: var(--color-danger, #b91c1c) !important;
}
</style>
