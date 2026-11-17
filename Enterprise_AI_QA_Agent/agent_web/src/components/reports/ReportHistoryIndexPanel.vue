<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { api } from "../../services/api";
import { HttpError } from "../../services/http";
import { t } from "../../services/i18n";
import type { ReportHistoryIndexAction } from "../../types";

const props = defineProps<{ action: ReportHistoryIndexAction }>();
const state = ref<"idle" | "saving" | "saved" | "failed" | "unavailable">("idle");
const message = ref("");
const retryable = ref(false);
let requestSequence = 0;
const canSubmit = computed(() => state.value === "idle" || (state.value === "failed" && retryable.value));

watch(() => [props.action.session_id, props.action.tool_job_id], () => {
  requestSequence++;
  state.value = "idle";
  message.value = "";
  retryable.value = false;
});
onBeforeUnmount(() => { requestSequence++; });

async function save() {
  if (!canSubmit.value) return;
  const action = { ...props.action };
  const sequence = ++requestSequence;
  state.value = "saving";
  message.value = "";
  try {
    const receipt = await api.indexAIStreamHistory(action.session_id, action.tool_job_id);
    if (sequence !== requestSequence) return;
    if (receipt.tool_job_id !== action.tool_job_id || receipt.source_kind !== action.source_kind) {
      throw new Error("history_index_receipt_identity_mismatch");
    }
    retryable.value = receipt.retryable === true;
    if (receipt.status === "saved" && receipt.retryable === false) {
      state.value = "saved";
    } else if (receipt.status === "not_configured") {
      state.value = "unavailable";
      message.value = "reports.history_unavailable";
    } else {
      state.value = "failed";
      message.value = receipt.reason === "original_source_invalid"
        ? "reports.history_source_invalid" : "reports.history_unconfirmed";
    }
  } catch (error) {
    if (sequence !== requestSequence) return;
    const status = error instanceof HttpError ? error.status : 0;
    const unavailable = [401, 403, 404].includes(status);
    state.value = unavailable ? "unavailable" : "failed";
    retryable.value = !unavailable;
    message.value = status === 401 || status === 403 ? "reports.history_forbidden"
      : status === 404 ? "reports.history_unavailable" : "reports.history_unconfirmed";
    console.warn("report_history_index_unconfirmed", { tool_job_id: action.tool_job_id, status });
  }
}
</script>

<template>
  <section class="content-section history-index-panel" aria-live="polite">
    <div class="section-header"><h4>{{ t("reports.history_title") }}</h4></div>
    <p>{{ t("reports.history_description") }}</p>
    <p v-if="state === 'saved'" role="status">{{ t("reports.history_saved") }}</p>
    <p v-else-if="message" role="alert">{{ t(message) }}</p>
    <button v-if="canSubmit || state === 'saving'" class="secondary-btn" :disabled="state === 'saving'" @click="save">
      {{ t(state === "saving" ? "reports.history_saving" : state === "failed" ? "reports.history_retry" : "reports.history_save") }}
    </button>
  </section>
</template>

<style scoped>
.history-index-panel { padding: 16px; border: 1px solid var(--border); border-radius: 12px; background: var(--surface); }
.section-header h4 { margin: 0; font-size: 16px; }
p { color: var(--muted); line-height: 1.6; }
[role="alert"] { color: var(--warning, #92400e); }
</style>
