import { ButtonItem, ConfirmModal, DialogButton, DropdownItem, PanelSectionRow, showModal } from "@decky/ui";
import React, { useState } from "react";
import { LuAlertCircle } from "react-icons/lu";
import {
  changeVoiceover, controlOperation, type Game, type InstalledStorage, isOperationActive, packageSize,
  transferProgress, type VoiceoverOperation, useVoiceovers,
} from "./voiceovers";

export const phaseLabels: Record<VoiceoverOperation["phase"], string> = {
  starting: "Подготовка",
  connecting: "Подключение к серверу",
  downloading: "Загрузка ZIP",
  retrying: "Ожидание повтора",
  pausing: "Ставим на паузу…",
  paused: "Загрузка на паузе",
  cancelling: "Отменяем загрузку…",
  verifying: "Проверка ZIP",
  applying: "Обновление файлов игры",
  done: "Готово",
  cancelled: "Загрузка отменена",
  failed: "Операция завершилась с ошибкой",
};
const compatibilityNote = "Совместимость с текущей сборкой Steam не подтверждена.";

export function OperationFeedback({ appid, removalOnly = false }: { appid: string; removalOnly?: boolean }) {
  const { operation, operationError, connectionNotice, commandPending } = useVoiceovers();
  const [showLog, setShowLog] = useState(false);
  const error = operationError?.appid === appid ? operationError.message : undefined;
  if (!operation || operation.appid !== appid || (removalOnly && operation.target !== null)) {
    return error ? <PanelSectionRow><div role="alert">{error}</div></PanelSectionRow> : null;
  }

  const { phase, total, received, retrySeconds, message, events, target } = operation;
  const progress = transferProgress(operation);
  const active = isOperationActive(operation);
  const canPause = target !== null && (phase === "connecting" || phase === "downloading" || phase === "retrying");
  const canResume = target !== null && (phase === "paused" || phase === "pausing");
  const canCancel = target !== null && (canPause || canResume || phase === "verifying" || phase === "starting");
  const statusLabel = target === null && (phase === "starting" || phase === "applying")
    ? "Восстановление исходных файлов" : phaseLabels[phase];

  return (
    <PanelSectionRow>
      <div style={{ display: "grid", gap: 8 }}>
        {phase !== "done" && <strong role="status">{statusLabel}</strong>}
        {phase === "done" && target === null && message && <div role="status">{message}</div>}
        {target && total > 0 && phase !== "done" && phase !== "cancelled" && (
          <div style={{ display: "grid", gap: 4 }}>
            <progress aria-label="Загрузка озвучки" max={total} value={received}
              style={{ width: "100%", height: 9, accentColor: "#83d7dd" }} />
            <div style={{ fontSize: 13, fontVariantNumeric: "tabular-nums" }}>
              {progress.percent}% · {progress.size}
              {progress.speed && ` · ${progress.speed}`}
            </div>
            {received < total && <div>Осталось {progress.remaining}</div>}
          </div>
        )}
        {message && phase !== "done" && <div role={phase === "failed" ? "alert" : undefined}>{message}</div>}
        {phase === "retrying" && <div>Следующая попытка через {retrySeconds} с</div>}
        {active && connectionNotice && <div role="status">{connectionNotice}</div>}
        {error && <div role="alert">{error}</div>}
        {(canPause || canResume || canCancel) && (
          <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
            {(canPause || canResume) && (
              <DialogButton focusable disabled={commandPending}
                onClick={() => void controlOperation(operation, canResume ? "resume" : "pause")}>
                {canResume ? "Продолжить" : "Пауза"}
              </DialogButton>
            )}
            {canCancel && (
              <DialogButton focusable disabled={commandPending} onClick={() => void controlOperation(operation, "cancel")}>
                Отменить загрузку
              </DialogButton>
            )}
          </div>
        )}
        {events.length > 0 && target && (
          <>
            <DialogButton focusable aria-expanded={showLog} onClick={() => setShowLog(!showLog)}>
              {showLog ? "Скрыть журнал" : "Журнал загрузки"}
            </DialogButton>
            {showLog && (
              <ul style={{ margin: 0, paddingInlineStart: 18, fontSize: 13, overflowWrap: "anywhere" }}>
                {events.map((event, index) => (
                  <li key={`${event.time}-${index}`}>
                    {new Date(event.time * 1000).toLocaleTimeString("ru")} · {event.message}
                  </li>
                ))}
              </ul>
            )}
          </>
        )}
      </div>
    </PanelSectionRow>
  );
}

function removalEstimate(storage: InstalledStorage | null) {
  if (!storage) return "Оценка свободного места недоступна.";
  if (storage.sameDisk) return `Освободится около ${packageSize(storage.gameDelta + storage.backupBytes)}.`;
  const gameDisk = storage.gameDelta < 0
    ? `На диске игры потребуется около ${packageSize(-storage.gameDelta)} для оригиналов.`
    : `На диске игры освободится около ${packageSize(storage.gameDelta)}.`;
  return `${gameDisk} На диске резервных копий освободится около ${packageSize(storage.backupBytes)}.`;
}

let removalDialog: ReturnType<typeof showModal> | undefined;

export function closeRemovalDialog() {
  removalDialog?.Close();
  removalDialog = undefined;
}

function confirmRemoval(game: Game) {
  const archive = game.options.find((option) => option.id === game.installed);
  const leftoverBytes = game.leftoverBytes;
  const leftovers = leftoverBytes != null;
  closeRemovalDialog();
  const modal = showModal(
    <ConfirmModal
      bDestructiveWarning
      strTitle={leftovers ? "Удалить остатки озвучки?" : "Удалить озвучку?"}
      strDescription={
        <div style={{ display: "grid", gap: 8 }}>
          <strong>{game.title}</strong>
          {leftovers
            ? <span>Игра удалена. Будут очищены оставшиеся файлы озвучки и её резервные копии.</span>
            : <span>Плагин вернёт исходные файлы игры. {removalEstimate(game.installedStorage)}</span>}
          {archive && <span>Размер ZIP для повторной установки — {packageSize(archive.bytes)}.</span>}
        </div>
      }
      strOKButtonText={leftovers ? "Удалить остатки" : "Удалить озвучку"}
      strCancelButtonText="Отмена"
      onOK={() => void changeVoiceover(game, null)}
    />,
    undefined,
    { bNeverPopOut: true, fnOnClose: () => { if (removalDialog === modal) removalDialog = undefined; } },
  );
  removalDialog = modal;
}

export function InstalledVoiceover({ game }: { game: Game }) {
  const { busy, loadError } = useVoiceovers();
  const details = [game.installedVendor, game.installedRelease].filter(Boolean).join(" · ");
  const storage = game.installedStorage;
  const leftoverBytes = game.leftoverBytes;
  let diskInfo: string | undefined;
  if (!game.gameInstalled && leftoverBytes == null) diskInfo = "Проверьте, доступна ли библиотека Steam.";
  else if (game.interrupted) diskInfo = "Сначала восстановите файлы со страницы игры.";
  else if (storage && !storage.sameDisk) diskInfo = removalEstimate(storage);
  const description = (
    <div style={{ display: "grid", gap: 3 }}>
      {details && <span>{details}</span>}
      {storage && <span>Вес на диске · {packageSize(storage.installedBytes)}</span>}
      {storage && storage.backupBytes > 0 && <span>Резервная копия · {packageSize(storage.backupBytes)}</span>}
      {leftoverBytes != null && (
        <span style={{ padding: "4px 6px", borderRadius: 4, color: "#ffdb99", backgroundColor: "rgba(232, 163, 58, .19)" }}>
          Игра удалена · Остатки озвучки{leftoverBytes > 0 ? ` · до ${packageSize(leftoverBytes)}` : ""}
        </span>
      )}
      {game.outdated && (
        <span style={{
          marginBlockStart: 3, padding: "4px 6px", borderRadius: 4,
          backgroundColor: "rgba(157, 186, 209, .12)",
        }}>
          {compatibilityNote}
        </span>
      )}
      {diskInfo && <span>{diskInfo}</span>}
    </div>
  );
  return (
    <>
      <PanelSectionRow>
        <ButtonItem layout="below" label={game.title}
          description={description}
          disabled={Boolean(busy || loadError) || (!game.gameInstalled && leftoverBytes == null) || game.interrupted}
          onClick={() => confirmRemoval(game)}>
          {busy === game.appid ? "Обработка…" : leftoverBytes != null ? "Удалить остатки" : "Удалить озвучку"}
        </ButtonItem>
      </PanelSectionRow>
      <OperationFeedback appid={game.appid} removalOnly />
    </>
  );
}

export function VoiceoverControls({ game }: { game: Game }) {
  const [selection, setSelection] = useState<string>();
  const [openedWithVoiceover] = useState(Boolean(game.installed));
  const { busy, loadError, operation } = useVoiceovers();
  const job = operation?.appid === game.appid ? operation : undefined;
  const active = isOperationActive(job);
  const removalFinished = openedWithVoiceover && !game.installed && job?.target === null && job.phase === "done";
  const options = game.options.map((option) => ({
    data: option.id,
    label: option.label + " · " + packageSize(option.bytes) +
      (option.id === game.installed ? " · установлена" : "") +
      (game.gameInstalled && !option.compatible ? " · другая сборка Steam" : ""),
  }));
  if (game.installed && !options.some((option) => option.data === game.installed)) {
    options.unshift({
      data: game.installed,
      label: [game.installedVersion, game.installedVendor, "установлена"].filter(Boolean).join(" · "),
    });
  }
  const requested = (active ? job?.target : selection) ?? (job?.phase === "failed" ? job.target : undefined);
  const selected = (options.some((option) => option.data === requested) ? requested : undefined) ??
    game.installed ?? game.defaultOption ?? options[0]?.data;
  const release = game.options.find((option) => option.id === selected);
  const removing = game.installed !== null && selected === game.installed;
  const target = removing || game.interrupted ? null : release?.id ?? null;

  let action = "Установить озвучку";
  if (game.interrupted) action = "Восстановить файлы";
  else if (removing) action = "Удалить озвучку";
  else if (job?.phase === "failed" && job.target === target && target) action = "Повторить загрузку";
  else if (game.installed) action = "Переключить вариант";

  let description = game.catalogStatus?.state === "announced" ? "Озвучка ещё не вышла" : "Установка пока недоступна";
  if (game.interrupted) description = "Предыдущая операция прервалась.";
  else if (removing) {
    description = [game.installedVendor, game.installedRelease, "установлена"].filter(Boolean).join(" · ");
    if (game.installedStorage) description += " · " + packageSize(game.installedStorage.installedBytes);
    if (game.outdated) description += ". " + compatibilityNote;
  } else if (release) {
    description = release.label;
    if (game.gameInstalled && !release.compatible) description += ". Пакет для другой сборки Steam.";
  }

  return (
    <>
      {options.length > 1 && (
        <PanelSectionRow>
          <DropdownItem label="Вариант" rgOptions={options} selectedOption={selected}
            disabled={Boolean(busy) || game.interrupted} onChange={({ data }) => setSelection(data)} />
        </PanelSectionRow>
      )}
      {active && release && <PanelSectionRow>{release.label}</PanelSectionRow>}
      {!active && !removalFinished &&
        (game.catalogStatus || !game.editionNotice || game.options.length > 0 || game.installed || game.interrupted) && (
        <PanelSectionRow>
          <ButtonItem layout="below" label={description}
            disabled={Boolean(busy || loadError) || !game.gameInstalled ||
              (!game.interrupted && !removing && !release?.compatible)}
            onClick={() => {
              if (removing && !game.interrupted) confirmRemoval(game);
              else void changeVoiceover(game, target);
            }}>
            <span style={{ whiteSpace: "normal" }}>{action}</span>
          </ButtonItem>
        </PanelSectionRow>
      )}
      {!active && !removalFinished && release && !removing && !game.interrupted && (
        <PanelSectionRow>
          <div>
            <div>Размер ZIP: {packageSize(release.bytes)}</div>
            {game.installSpace && (
              <>
                <div>Свободно на диске игры: {packageSize(game.installSpace.gameFree)}</div>
                {!game.installSpace.sameDisk && (
                  <div>Свободно на диске загрузок: {packageSize(game.installSpace.downloadFree)}</div>
                )}
                <div>{game.installSpace.downloadFree < release.bytes
                  ? "Для загрузки ZIP может не хватить места."
                  : "Для распаковки и резервных копий потребуется дополнительное место."}</div>
              </>
            )}
          </div>
        </PanelSectionRow>
      )}
      {!game.gameInstalled && (game.options.length > 0 || game.installed) && (
        <PanelSectionRow>
          <div role="note" style={{
            display: "flex", alignItems: "center", justifyContent: "center", textAlign: "center",
            gap: 9, padding: "8px 10px", borderRadius: 5,
            background: "rgba(221, 171, 70, .13)", border: "1px solid rgba(221, 171, 70, .38)",
            color: "#f3d694", fontSize: 14, fontWeight: 500,
          }}>
            <LuAlertCircle aria-hidden="true" size={17} style={{ flexShrink: 0 }} />
            Сначала установите игру в Steam.
          </div>
        </PanelSectionRow>
      )}
      <OperationFeedback appid={game.appid} />
      {game.unavailableOptions.map((option) => <PanelSectionRow key={option}>{option}</PanelSectionRow>)}
    </>
  );
}
