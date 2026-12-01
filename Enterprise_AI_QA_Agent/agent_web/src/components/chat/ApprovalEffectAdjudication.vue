<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { api } from "../../services/api";
import { HttpError } from "../../services/http";
import { t } from "../../services/i18n";
import type { FrameworkApprovalEffectAdjudication, FrameworkApprovalProgress, OperatorPrincipal } from "../../types";

const props = defineProps<{ sessionId: string; item: FrameworkApprovalProgress }>();
const emit = defineEmits<{ submitted: [receipt: FrameworkApprovalEffectAdjudication] }>();
const credential = ref("");
const principal = ref<OperatorPrincipal | null>(null);
const selectedObserver = ref("");
const outcome = ref<"" | "observed_applied" | "observed_not_applied">("");
const note = ref("");
const acknowledged = ref(false);
const verifying = ref(false);
const submitting = ref(false);
const error = ref("");
const receipt = ref<FrameworkApprovalEffectAdjudication | null>(null);
let scopeEpoch = 0;
let identityEpoch = 0;
let mounted = true;

const observations = computed(() => (props.item.effect_observations || []).filter(
  (item) => typeof item.observation_sha256 === "string" && /^[0-9a-f]{64}$/.test(item.observation_sha256)));
const eligible = computed(() => props.item.tool_key === "api-test-runner" && props.item.decision === "approved"
  && props.item.phase === "recovery_required" && !props.item.effect_adjudication && observations.value.length > 0);
const selected = computed(() => observations.value.find((item) => item.observer_tool_job_id === selectedObserver.value));
const permitted = computed(() => principal.value?.permissions.includes("framework.approvals.adjudicate") === true);
const canSubmit = computed(() => eligible.value && permitted.value && selected.value && outcome.value
  && note.value.trim().length > 0 && note.value.trim().length <= 2000 && acknowledged.value
  && credential.value.trim() && !verifying.value && !submitting.value && !receipt.value);

function forgetIdentity() {
  identityEpoch += 1;
  principal.value = null;
  verifying.value = false;
  acknowledged.value = false;
}

watch(credential, forgetIdentity, { flush: "sync" });
watch(selectedObserver, () => { acknowledged.value = false; });
watch(() => JSON.stringify([props.sessionId, props.item.approval_id, props.item.phase, props.item.decision,
  props.item.tool_key, props.item.effect_adjudication?.id || "",
  observations.value.map((item) => `${item.observer_tool_job_id}:${item.observation_sha256}`).sort()]), () => {
  scopeEpoch += 1;
  forgetIdentity();
  credential.value = "";
  selectedObserver.value = observations.value[0]?.observer_tool_job_id || "";
  outcome.value = "";
  note.value = "";
  acknowledged.value = false;
  submitting.value = false;
  error.value = "";
  receipt.value = null;
}, { immediate: true, flush: "sync" });
onBeforeUnmount(() => { mounted = false; scopeEpoch += 1; credential.value = ""; forgetIdentity(); });

async function verifyIdentity() {
  if (!credential.value.trim() || verifying.value || submitting.value || receipt.value) return;
  forgetIdentity();
  const scope = scopeEpoch;
  const identity = identityEpoch;
  verifying.value = true;
  error.value = "";
  try {
    const result = await api.getCurrentOperator(credential.value.trim());
    if (mounted && scope === scopeEpoch && identity === identityEpoch) principal.value = result;
  } catch {
    if (mounted && scope === scopeEpoch && identity === identityEpoch) {
      credential.value = "";
      forgetIdentity();
      error.value = t("approvalPanel.personal_identity_failed");
    }
  } finally {
    if (mounted && scope === scopeEpoch && identity === identityEpoch) verifying.value = false;
  }
}

async function submit() {
  if (!canSubmit.value || !selected.value?.observation_sha256 || !outcome.value) return;
  const scope = scopeEpoch;
  submitting.value = true;
  error.value = "";
  try {
    const result = await api.adjudicateFrameworkApprovalEffect(props.sessionId, props.item.approval_id, {
      observer_tool_job_id: selected.value.observer_tool_job_id,
      observation_sha256: selected.value.observation_sha256,
      effect_outcome: outcome.value, note: note.value.trim(),
    }, credential.value.trim());
    if (mounted && scope === scopeEpoch) { receipt.value = result; emit("submitted", result); }
  } catch (failure) {
    if (mounted && scope === scopeEpoch) {
      const status = failure instanceof HttpError ? failure.status : 0;
      error.value = t(status === 401 || status === 403 ? "approvalPanel.personal_identity_failed"
        : status === 409 ? "approvalPanel.adjudication_changed" : "approvalPanel.adjudication_incomplete");
    }
  } finally {
    if (mounted && scope === scopeEpoch) { credential.value = ""; forgetIdentity(); submitting.value = false; }
  }
}
</script>

<template>
  <form v-if="eligible" class="approval-effect-adjudication-form" @submit.prevent="submit">
    <strong>{{ t("approvalPanel.adjudication_title") }}</strong>
    <p>{{ t("approvalPanel.adjudication_explanation") }}</p>
    <label :for="`personal-credential-${item.approval_id}`">{{ t("approvalPanel.personal_credential") }}</label>
    <input :id="`personal-credential-${item.approval_id}`" v-model="credential" name="personalCredential"
      type="password" autocomplete="off" :spellcheck="false" :disabled="verifying || submitting || !!receipt" />
    <small>{{ t("approvalPanel.personal_credential_ephemeral") }}</small>
    <button name="verifyOperator" type="button" :disabled="!credential.trim() || verifying || submitting || !!receipt"
      @click="verifyIdentity">{{ t("approvalPanel.verify_operator") }}</button>
    <p v-if="principal">{{ principal.subject }} · {{ principal.credential_id }}</p>
    <p v-if="principal && !permitted">{{ t("approvalPanel.adjudication_permission_missing") }}</p>
    <label :for="`adjudication-observation-${item.approval_id}`">{{ t("approvalPanel.adjudication_observation") }}</label>
    <select :id="`adjudication-observation-${item.approval_id}`" v-model="selectedObserver" name="adjudicationObservation"
      :disabled="submitting || !!receipt">
      <option v-for="observation in observations" :key="observation.observer_tool_job_id" :value="observation.observer_tool_job_id">
        {{ observation.observer_tool_job_id }} · {{ observation.observed_at }}
      </option>
    </select>
    <label :for="`adjudication-outcome-${item.approval_id}`">{{ t("approvalPanel.adjudication_outcome") }}</label>
    <select :id="`adjudication-outcome-${item.approval_id}`" v-model="outcome" name="effectOutcome" :disabled="submitting || !!receipt">
      <option value="" disabled>{{ t("approvalPanel.adjudication_choose_outcome") }}</option>
      <option value="observed_applied">{{ t("approvalPanel.adjudication_observed_applied") }}</option>
      <option value="observed_not_applied">{{ t("approvalPanel.adjudication_observed_not_applied") }}</option>
    </select>
    <label :for="`adjudication-note-${item.approval_id}`">{{ t("approvalPanel.adjudication_note") }}</label>
    <textarea :id="`adjudication-note-${item.approval_id}`" v-model="note" name="adjudicationNote" maxlength="2000"
      :disabled="submitting || !!receipt" />
    <label><input v-model="acknowledged" type="checkbox" name="acknowledgeLostResponse" :disabled="submitting || !!receipt" />
      {{ t("approvalPanel.adjudication_acknowledgement") }}</label>
    <button type="submit" name="submitEffectAdjudication" :disabled="!canSubmit">{{ t("approvalPanel.adjudication_submit") }}</button>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-if="receipt" role="status">{{ t("approvalPanel.adjudication_failed_settlement") }} · {{ receipt.id }}</p>
  </form>
</template>

<style scoped>
.approval-effect-adjudication-form { display: grid; gap: 8px; margin-top: 12px; padding: 12px; border: 1px solid var(--border-color, #d1d5db); border-radius: 8px; }
.approval-effect-adjudication-form p { margin: 0; }
.approval-effect-adjudication-form input:not([type="checkbox"]), select, textarea { min-width: 0; width: 100%; box-sizing: border-box; }
.approval-effect-adjudication-form button { justify-self: start; }
</style>
