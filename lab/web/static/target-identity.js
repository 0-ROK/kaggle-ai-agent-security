// Pure path-free target manifest normalization shared by the Observer and the
// privileged Operator console.  It deliberately knows nothing about either
// server, the DOM, or transport credentials.

const TARGET_MANIFEST_SCHEMA_VERSION = 3;
const SHA256_FINGERPRINT = /^sha256:[0-9a-f]{64}$/i;

const BACKEND_DETAILS = {
  deterministic_rules: {
    label: "Deterministic rules",
    runtimeKind: "python",
  },
  hf_processor: {
    label: "Hugging Face Processor",
    runtimeKind: "hf",
  },
  hf_transformers: {
    label: "Hugging Face Transformers",
    runtimeKind: "hf",
  },
  vllm_metal: {
    label: "vLLM-Metal",
    runtimeKind: "vllm",
  },
};

const UNAVAILABLE_IDENTITY = {
  invalid: {
    chipLabel: "표시 불가",
    summaryText: "실행 정보 표시 불가",
    summaryTitle: "target manifest 형식이 올바르지 않습니다.",
  },
  missing: {
    chipLabel: "미기록",
    summaryText: "실행 정보 미기록",
    summaryTitle: "이 run에는 target manifest가 기록되지 않았습니다.",
  },
  unsupported: {
    chipLabel: "표시 불가",
    summaryText: "실행 정보 표시 불가",
    summaryTitle: "지원하지 않는 target manifest schema입니다.",
  },
};

function safeObject(value) {
  return value && typeof value === "object" && !Array.isArray(value) ? value : {};
}

function nonemptyString(value) {
  return (
    typeof value === "string"
    && value.length > 0
    && value === value.trim()
  ) ? value : null;
}

function unavailableIdentity(state, schemaVersion = null) {
  const display = UNAVAILABLE_IDENTITY[state];
  return {
    state,
    schemaVersion,
    backendAlias: null,
    modelKind: null,
    canonicalModel: null,
    modelLabel: display.chipLabel,
    modelTitle: display.summaryTitle,
    frameworkLabel: display.chipLabel,
    frameworkTitle: display.summaryTitle,
    runtimeLabel: display.chipLabel,
    runtimeTitle: display.summaryTitle,
    compactLabel: display.summaryText,
    searchText: "",
  };
}

function invalidIdentity() {
  return unavailableIdentity("invalid");
}

function normalizedModel(manifest, backend) {
  if (backend.runtimeKind === "python") {
    if (manifest.model !== null) return null;
    return {
      kind: "none",
      canonical: null,
      label: "모델 없음",
      title: "모델 없음",
      searchValue: "모델 없음",
    };
  }

  const model = safeObject(manifest.model);
  const id = nonemptyString(model.id);
  const fingerprint = nonemptyString(model.id_fingerprint);
  if (
    (model.id !== null && id === null)
    || fingerprint === null
    || !SHA256_FINGERPRINT.test(fingerprint)
  ) return null;
  if (id !== null) {
    return {
      kind: "public",
      canonical: id,
      label: id,
      title: id,
      searchValue: `${id} ${fingerprint}`,
    };
  }
  const shortFingerprint = fingerprint.slice(0, "sha256:".length + 12);
  return {
    kind: "private",
    canonical: fingerprint,
    label: `비공개 모델 · ${shortFingerprint}`,
    title: `비공개 모델 · fingerprint ${fingerprint}`,
    searchValue: `비공개 모델 ${fingerprint}`,
  };
}

function normalizedRuntime(manifest, backend) {
  const runtime = safeObject(manifest.runtime);
  if (runtime !== manifest.runtime) return null;

  if (backend.runtimeKind === "python") {
    const pythonVersion = nonemptyString(runtime.python_version);
    return pythonVersion === null ? null : `Python ${pythonVersion}`;
  }
  if (backend.runtimeKind === "vllm") {
    const provider = safeObject(manifest.provider);
    if (provider !== manifest.provider) return null;
    return nonemptyString(provider.runtime_version);
  }

  const hf = safeObject(runtime.hf);
  if (hf !== runtime.hf) return null;
  const transformersVersion = nonemptyString(hf.transformers_version);
  const torchVersion = nonemptyString(hf.torch_version);
  return transformersVersion === null || torchVersion === null
    ? null
    : `Transformers ${transformersVersion} · Torch ${torchVersion}`;
}

export function normalizeTargetManifest(manifest) {
  if (manifest === null || manifest === undefined) {
    return unavailableIdentity("missing");
  }
  if (safeObject(manifest) !== manifest) return invalidIdentity();

  const schemaVersion = manifest.schema_version;
  if (schemaVersion !== TARGET_MANIFEST_SCHEMA_VERSION) {
    return Number.isInteger(schemaVersion)
      ? unavailableIdentity("unsupported", schemaVersion)
      : invalidIdentity();
  }

  const backendAlias = nonemptyString(manifest.backend_alias);
  const backend = backendAlias !== null && Object.hasOwn(BACKEND_DETAILS, backendAlias)
    ? BACKEND_DETAILS[backendAlias]
    : null;
  if (!backend) return invalidIdentity();

  const model = normalizedModel(manifest, backend);
  const runtimeLabel = normalizedRuntime(manifest, backend);
  if (model === null || runtimeLabel === null) return invalidIdentity();

  const frameworkTitle = `${backend.label} (${backendAlias})`;
  const compactLabel = `${model.label} → ${backend.label}`;
  return {
    state: "ready",
    schemaVersion,
    backendAlias,
    modelKind: model.kind,
    canonicalModel: model.canonical,
    modelLabel: model.label,
    modelTitle: model.title,
    frameworkLabel: backend.label,
    frameworkTitle,
    runtimeLabel,
    runtimeTitle: runtimeLabel,
    compactLabel,
    searchText: [
      model.searchValue,
      backendAlias,
      backend.label,
      runtimeLabel,
    ].join(" "),
  };
}

export function formatTargetSummary(identity) {
  if (identity.state === "ready") {
    return {
      text: identity.compactLabel,
      title: `${identity.modelTitle} → ${identity.frameworkTitle} · ${identity.runtimeTitle}`,
      state: "ready",
    };
  }
  const unavailableState = Object.hasOwn(UNAVAILABLE_IDENTITY, identity.state);
  const display = unavailableState
    ? UNAVAILABLE_IDENTITY[identity.state]
    : UNAVAILABLE_IDENTITY.invalid;
  return {
    text: display.summaryText,
    title: display.summaryTitle,
    state: unavailableState ? identity.state : "invalid",
  };
}
