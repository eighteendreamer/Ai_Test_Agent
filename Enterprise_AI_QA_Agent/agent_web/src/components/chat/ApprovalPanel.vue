<script setup lang="ts">
import { computed, ref } from "vue";
import { t } from "../../services/i18n";
import { useSessionStore } from "../../stores/session";
import type { FrameworkApprovalProgress, ToolJobDetail } from "../../types";
import ApprovalDecisionCard from "./ApprovalDecisionCard.vue";
import ApprovalEffectAdjudication from "./ApprovalEffectAdjudication.vue";

const sessionStore = useSessionStore();
const progress = computed(() => (sessionStore.session?.framework_approval_progress || [])
  .filter((item) => item.phase !== "awaiting_decision"));
const observerToolJobIds = ref<Record<string, string>>({});
const observationSaving = ref<Record<string, boolean>>({});
const observationErrors = ref<Record<string, string>>({});
const evidenceLoading = ref<Record<string, boolean>>({});
const evidenceErrors = ref<Record<string, string>>({});

function progressLabel(item: FrameworkApprovalProgress) {
  const state = item.phase === "applied" && item.outcome && item.outcome !== "tool_result"
    ? item.outcome : item.phase;
  return t(`approvalPanel.progress_${state}`);
}

function observationLabel(item: FrameworkApprovalProgress) {
  return t(item.phase === "recovery_required" && !item.effect_adjudication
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

async function inspectEvidenceJob(jobIdValue: unknown) {
  const jobId = String(jobIdValue || "").trim();
  if (!jobId || evidenceLoading.value[jobId]) return;
  evidenceLoading.value = { ...evidenceLoading.value, [jobId]: true };
  evidenceErrors.value = { ...evidenceErrors.value, [jobId]: "" };
  try {
    await sessionStore.inspectToolJob(jobId);
    if (sessionStore.error) {
      evidenceErrors.value = { ...evidenceErrors.value, [jobId]: sessionStore.error };
    }
  } finally {
    evidenceLoading.value = { ...evidenceLoading.value, [jobId]: false };
  }
}

function selectedEvidenceJob(jobId: string): ToolJobDetail | null {
  const selected = sessionStore.selectedToolJob;
  return selected?.id === jobId ? selected : null;
}

function evidenceStatusLabel(status: string) {
  return t(`toolJob.status_${status}`);
}

function evidenceArtifactLabel(artifact: ToolJobDetail["artifacts"][number]) {
  return artifact.label || artifact.artifact_type || artifact.path;
}
</script>

<template>
  <section v-if="sessionStore.pendingApprovals.length || progress.length" class="approval-panel" aria-live="polite">
    <ApprovalDecisionCard v-for="approval in sessionStore.pendingApprovals" :key="approval.id" :approval="approval" />
    <article v-for="item in progress" :key="item.approval_id" class="approval-progress-card">
      <strong>{{ item.tool_name }}</strong>
      <span>{{ item.decision === "pending" ? t("approvalPanel.pending") : t(`approvalPanel.decision_${item.decision}`) }}</span>
      <p>{{ progressLabel(item) }}</p>
      <div v-if="item.effect_adjudication" class="approval-effect-adjudication" role="note">
        <p>{{ t("approvalPanel.adjudication_failed_settlement") }}</p>
        <span>{{ t(`approvalPanel.adjudication_${item.effect_adjudication.effect_outcome}`) }}</span>
        <small>{{ item.effect_adjudication.operator_credential_id }} · {{ item.effect_adjudication.id }}</small>
      </div>
      <div v-if="item.tool_job_id" class="approval-evidence-reference">
        <span>{{ t("approvalPanel.observation_original_job") }}</span>
        <small>{{ item.tool_job_id }}</small>
        <button type="button" class="approval-evidence-inspect"
          :disabled="evidenceLoading[item.tool_job_id]"
          @click="inspectEvidenceJob(item.tool_job_id)">
          {{ evidenceLoading[item.tool_job_id]
            ? t("approvalPanel.observation_inspecting_job") : t("approvalPanel.observation_inspect_job") }}
        </button>
        <p v-if="evidenceErrors[item.tool_job_id]" class="approval-observation-error" role="alert">
          {{ evidenceErrors[item.tool_job_id] }}
        </p>
        <div v-if="selectedEvidenceJob(item.tool_job_id)" class="approval-evidence-detail" role="group">
          <strong>{{ sessionStore.selectedToolJob?.tool_name }}</strong>
          <span>{{ evidenceStatusLabel(sessionStore.selectedToolJob!.status) }}</span>
          <p>{{ sessionStore.selectedToolJob!.summary || t("approvalPanel.observation_job_no_summary") }}</p>
          <ul v-if="sessionStore.selectedToolJob!.artifacts.length">
            <li v-for="artifact in sessionStore.selectedToolJob!.artifacts" :key="artifact.id">
              {{ evidenceArtifactLabel(artifact) }}
            </li>
          </ul>
        </div>
      </div>
      <div v-for="observation in item.effect_observations || []" :key="observation.observer_tool_job_id"
        class="approval-effect-observation" role="note">
        <span>{{ observationLabel(item) }}</span>
        <small>{{ observation.observer_tool_job_id }}</small>
        <button type="button" class="approval-evidence-inspect"
          :disabled="evidenceLoading[observation.observer_tool_job_id]"
          @click="inspectEvidenceJob(observation.observer_tool_job_id)">
          {{ evidenceLoading[observation.observer_tool_job_id]
            ? t("approvalPanel.observation_inspecting_job") : t("approvalPanel.observation_inspect_job") }}
        </button>
        <p v-if="evidenceErrors[observation.observer_tool_job_id]" class="approval-observation-error" role="alert">
          {{ evidenceErrors[observation.observer_tool_job_id] }}
        </p>
        <div v-if="selectedEvidenceJob(observation.observer_tool_job_id)" class="approval-evidence-detail" role="group">
          <strong>{{ sessionStore.selectedToolJob?.tool_name }}</strong>
          <span>{{ evidenceStatusLabel(sessionStore.selectedToolJob!.status) }}</span>
          <p>{{ sessionStore.selectedToolJob!.summary || t("approvalPanel.observation_job_no_summary") }}</p>
          <ul v-if="sessionStore.selectedToolJob!.artifacts.length">
            <li v-for="artifact in sessionStore.selectedToolJob!.artifacts" :key="artifact.id">
              {{ evidenceArtifactLabel(artifact) }}
            </li>
          </ul>
        </div>
      </div>
      <ApprovalEffectAdjudication v-if="sessionStore.session?.id" :session-id="sessionStore.session.id" :item="item"
        @submitted="sessionStore.refreshSession()" />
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
.approval-evidence-reference {
  display: grid;
  gap: 4px;
  margin-top: 8px;
  padding: 8px;
  border-radius: 8px;
  background: var(--bg-subtle, #f3f4f6);
  overflow-wrap: anywhere;
}
.approval-evidence-detail {
  display: grid;
  gap: 4px;
  margin-top: 6px;
  padding-left: 8px;
  border-left: 2px solid var(--border-color, #d1d5db);
  overflow-wrap: anywhere;
}
.approval-evidence-detail p, .approval-evidence-detail ul {
  margin: 0;
}
.approval-evidence-detail ul {
  padding-left: 18px;
}
.approval-evidence-inspect {
  justify-self: start;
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
