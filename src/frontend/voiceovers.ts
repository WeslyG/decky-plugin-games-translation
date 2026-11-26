import { callable } from "@decky/api";
import { Router } from "@decky/ui";
import { useSyncExternalStore } from "react";

export type InstalledStorage = {
  installedBytes: number;
  gameDelta: number;
  backupBytes: number;
  sameDisk: boolean;
};

export type Game = {
  appid: string;
  title: string;
  gameInstalled: boolean;
  installSpace?: { gameFree: number; downloadFree: number; sameDisk: boolean } | null;
  options: { id: string; label: string; vendor: string; version: string; bytes: number; compatible: boolean }[];
  defaultOption: string | null;
  unavailableOptions: string[];
  editionNotice?: { label: string; note: string } | null;
  catalogStatus?: { state: string; label: string; note: string } | null;
  installed: string | null;
  installedVersion: string | null;
  installedRelease: string | null;
  installedVendor: string | null;
  installedStorage: InstalledStorage | null;
  leftoverBytes?: number | null;
  interrupted: boolean;
  outdated: boolean;
};

const listGames = callable<[includeUninstalled: boolean], { games?: Game[]; error?: string }>("list_games");

export type StorageItem = {
  id: string;
  kind: "download" | "temporary" | "recovery" | "protected" | "backup";
  title: string;
  reason: string;
  bytes: number | null;
  disk: string;
  path: string;
  recordedPath?: string;
  action: "delete" | "retry" | "recover" | "review";
  appid?: string;
  target?: string;
  received?: number;
  total?: number;
  expiresAt?: number;
};

type StorageReply = { items?: StorageItem[]; error?: string };
export const listStorage = callable<[], StorageReply>("list_storage");
export const cleanStorage = callable<[id: string], StorageReply>("clean_storage_item");
export type TransferAction = "pause" | "resume" | "cancel";
type OperationPhase = "starting" | "connecting" | "downloading" | "retrying" | "pausing" | "paused" |
  "cancelling" | "verifying" | "applying" | "done" | "cancelled" | "failed";
export type VoiceoverOperation = {
  id: string;
  appid: string;
  target: string | null;
  phase: OperationPhase;
  received: number;
  total: number;
  speed: number;
  retrySeconds: number;
  message: string;
  events: { time: number; message: string }[];
};

type OperationReply = { job?: VoiceoverOperation | null; error?: string };
const start = callable<[appid: string, expected: string | null, target: string | null], OperationReply>("start_voiceover");
const getOperation = callable<[], OperationReply>("voiceover_status");
const control = callable<[id: string, action: TransferAction], OperationReply>("control_voiceover");
const resumeStorage = callable<[id: string], OperationReply>("resume_storage_download");

type Snapshot = {
  games?: Game[];
  loadError?: string;
  operationError?: { appid: string; message: string };
  operation?: VoiceoverOperation;
  connectionNotice?: string;
  busy?: string;
  commandPending?: boolean;
};

let snapshot: Snapshot = {};
let requestId = 0;
let operationRevision = 0;
let pollTimer: number | undefined;
let polling = false;
let commandPending = false;
let disposed = false;
const listeners = new Set<() => void>();

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

function getSnapshot() {
  return snapshot;
}

function update(changes: Partial<Snapshot>) {
  snapshot = { ...snapshot, ...changes };
  for (const listener of listeners) listener();
}

export function useVoiceovers() {
  return useSyncExternalStore(subscribe, getSnapshot);
}

export async function refreshVoiceovers() {
  const id = ++requestId;
  try {
    const { games, error } = await listGames(true);
    if (id === requestId) update({ games: games ?? snapshot.games, loadError: error });
  } catch (error) {
    if (id === requestId) update({ loadError: String(error) });
  }
}

export function isOperationActive(operation: VoiceoverOperation | undefined) {
  return operation !== undefined && !["done", "failed", "cancelled"].includes(operation.phase);
}

function schedulePoll() {
  window.clearTimeout(pollTimer);
  if (!disposed && isOperationActive(snapshot.operation)) {
    pollTimer = window.setTimeout(() => void refreshOperation(), 750);
  }
}

function acceptOperation(operation: VoiceoverOperation | null) {
  const active = isOperationActive(operation ?? undefined);
  const finished = !active && operation !== null &&
    (snapshot.operation?.id !== operation.id || snapshot.operation.phase !== operation.phase);
  update({ operation: operation ?? undefined, busy: active ? operation?.appid : undefined, connectionNotice: undefined });
  if (finished) void refreshVoiceovers();
}

export async function refreshOperation() {
  if (disposed || polling || commandPending) return;
  const revision = operationRevision;
  polling = true;
  try {
    const { job, error } = await getOperation();
    if (error) throw new Error(error);
    if (!disposed && revision === operationRevision) acceptOperation(job ?? null);
  } catch {
    if (!disposed && revision === operationRevision && isOperationActive(snapshot.operation)) {
      update({ connectionNotice: "Связь с Decky прервалась. Проверяем состояние…" });
    }
  } finally {
    polling = false;
    if (!disposed && revision !== operationRevision && !commandPending) void refreshOperation();
    else schedulePoll();
  }
}

async function requestOperation(appid: string, request: () => Promise<OperationReply>, starting = false) {
  if (commandPending) return;
  operationRevision++;
  commandPending = true;
  update({ commandPending: true, busy: starting ? appid : snapshot.busy, operationError: undefined });
  try {
    const { job, error } = await request();
    if (error) throw new Error(error);
    if (!disposed && job) acceptOperation(job);
  } catch (error) {
    if (!disposed) {
      update({ operationError: { appid, message: error instanceof Error ? error.message : String(error) } });
    }
  } finally {
    commandPending = false;
    if (!disposed) {
      update({ commandPending: false, busy: isOperationActive(snapshot.operation) ? snapshot.operation?.appid : undefined });
      void refreshOperation();
    }
    schedulePoll();
  }
}

export async function changeVoiceover(game: Game, target: string | null) {
  if (snapshot.busy || (!game.gameInstalled && (target !== null || game.leftoverBytes == null))) return;
  if (Router?.RunningApps?.some((app) => String(app.appid) === game.appid)) {
    update({ operationError: { appid: game.appid, message: "Закройте игру перед изменением озвучки." } });
    return;
  }
  await requestOperation(game.appid, () => start(game.appid, game.installed, target), true);
}

export async function controlOperation(operation: VoiceoverOperation, action: TransferAction) {
  await requestOperation(operation.appid, () => control(operation.id, action));
}

export async function resumeStorageDownload(item: StorageItem) {
  if (item.appid && !snapshot.busy) {
    await requestOperation(item.appid, () => resumeStorage(item.id), true);
  }
}

export function disposeVoiceovers() {
  disposed = true;
  window.clearTimeout(pollTimer);
}

const formatAmount = new Intl.NumberFormat("ru", { maximumFractionDigits: 1 });

export function packageSize(bytes: number) {
  if (bytes >= 1024 ** 3) return formatAmount.format(bytes / 1024 ** 3) + " ГиБ";
  if (bytes >= 1024 ** 2) return formatAmount.format(bytes / 1024 ** 2) + " МиБ";
  if (bytes >= 1024) return formatAmount.format(bytes / 1024) + " КиБ";
  return bytes + " Б";
}

export function transferProgress(operation: VoiceoverOperation) {
  const { received, total, speed } = operation;
  const remaining = Math.max(0, total - received);
  return {
    percent: total > 0 ? Math.floor(Math.min(100, Math.max(0, received * 100 / total))) : null,
    size: total > 0 ? `${packageSize(received)} из ${packageSize(total)}` : packageSize(received),
    remaining: total > 0 ? packageSize(remaining) : null,
    speed: speed > 0 ? `${packageSize(speed)}/с` : null,
  };
}
