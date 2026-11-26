import { ButtonItem, ConfirmModal, DialogButton, PanelSection, PanelSectionRow, showModal } from "@decky/ui";
import React, { useCallback, useEffect, useRef, useState } from "react";
import { OperationFeedback } from "./VoiceoverControls";
import {
  changeVoiceover, cleanStorage, type Game, isOperationActive, listStorage, packageSize,
  resumeStorageDownload, type StorageItem, useVoiceovers,
} from "./voiceovers";

export function StoragePanel() {
  const { games, busy, operation, operationError, commandPending } = useVoiceovers();
  const [items, setItems] = useState<StorageItem[] | undefined>();
  const [error, setError] = useState<string>();
  const [cleaning, setCleaning] = useState(false);
  const request = useRef(0);
  const cleaningNow = useRef(false);

  const updateStorage = useCallback(async (id?: string) => {
    const revision = ++request.current;
    try {
      const reply = await (id ? cleanStorage(id) : listStorage());
      if (revision !== request.current) return;
      if (reply.items) setItems(reply.items);
      setError(reply.error);
    } catch (failure) {
      if (revision === request.current) setError(String(failure));
    }
  }, []);

  async function removeItem(id: string) {
    if (cleaningNow.current) return;
    cleaningNow.current = true;
    setCleaning(true);
    try {
      await updateStorage(id);
    } finally {
      cleaningNow.current = false;
      setCleaning(false);
    }
  }

  useEffect(() => {
    const initial = window.setTimeout(() => void updateStorage(), 0);
    const timer = window.setInterval(() => {
      if (!cleaningNow.current) void updateStorage();
    }, 12_000);
    return () => {
      window.clearTimeout(initial);
      window.clearInterval(timer);
    };
  }, [updateStorage]);

  const byId = new Map(games?.map((game) => [game.appid, game]));
  const visible = items?.filter((item) => {
    const game = item.appid ? byId.get(item.appid) : undefined;
    return item.kind !== "backup" || (!game?.installedStorage && game?.leftoverBytes == null);
  });
  const feedback = operation?.target ? operation.appid : operationError?.appid;
  const activeDownload = operation?.target && isOperationActive(operation) ? operation : undefined;
  const downloads = visible?.filter((item) => item.kind === "download" &&
    !(activeDownload && item.appid === activeDownload.appid && item.target === activeDownload.target));
  const otherItems = visible?.filter((item) => item.kind !== "download");

  const finishedOperation = operation && !isOperationActive(operation) ? `${operation.id}:${operation.phase}` : undefined;
  useEffect(() => {
    if (finishedOperation && !cleaningNow.current) void updateStorage();
  }, [finishedOperation, updateStorage]);

  function confirmDelete(item: StorageItem) {
    showModal(
      <ConfirmModal
        bDestructiveWarning
        strTitle="Удалить незавершённую загрузку?"
        strDescription="Для установки этого ZIP потребуется скачать его заново."
        strOKButtonText="Удалить загрузку"
        strCancelButtonText="Отмена"
        onOK={() => void removeItem(item.id)}
      />,
      undefined,
      { bNeverPopOut: true },
    );
  }

  function row(item: StorageItem, game?: Game) {
    const disabled = Boolean(busy || commandPending || cleaning);
    const resume = item.kind === "download" && game?.gameInstalled && !game.interrupted &&
      game.options.some((option) => option.id === item.target && option.compatible);
    const downloadProgress = item.received != null && item.total != null
      ? `${packageSize(item.received)} из ${packageSize(item.total)}`
      : undefined;
    const title = [item.title, game?.title].filter(Boolean).join(" · ");
    return (
      <PanelSectionRow key={item.id}>
        <div style={{ display: "grid", gap: 5, overflowWrap: "anywhere" }}>
          <strong>{title}</strong>
          <span>{item.bytes == null ? "Размер не определён" : packageSize(item.bytes)} · {item.disk}</span>
          <span>{item.reason}</span>
          {downloadProgress && <span>{downloadProgress}</span>}
          {item.expiresAt && <span>До {new Date(item.expiresAt * 1000).toLocaleString("ru")}</span>}
          {item.action === "review" && <span style={{ opacity: .75 }}>{item.recordedPath ?? item.path}</span>}
          {resume && (
            <DialogButton focusable disabled={disabled} onClick={() => void resumeStorageDownload(item)}>
              Продолжить
            </DialogButton>
          )}
          {item.action === "delete" && (
            <DialogButton focusable disabled={disabled} onClick={() => confirmDelete(item)}>
              Удалить загрузку
            </DialogButton>
          )}
          {item.action === "retry" && (
            <DialogButton focusable disabled={disabled} onClick={() => void removeItem(item.id)}>
              Повторить очистку
            </DialogButton>
          )}
          {item.action === "recover" && game && (
            <DialogButton focusable disabled={disabled} onClick={() => void changeVoiceover(game, null)}>
              Восстановить файлы
            </DialogButton>
          )}
        </div>
      </PanelSectionRow>
    );
  }

  return (
    <>
      <PanelSection title="Загрузки">
        {activeDownload && <PanelSectionRow><strong>{byId.get(activeDownload.appid)?.title ?? "Загрузка озвучки"}</strong></PanelSectionRow>}
        {feedback && <OperationFeedback appid={feedback} />}
        {!activeDownload && downloads?.length === 0 && <PanelSectionRow>Загрузок нет.</PanelSectionRow>}
        {downloads?.map((item) => row(item, item.appid ? byId.get(item.appid) : undefined))}
      </PanelSection>
      <PanelSection title="Место на диске">
        {error && <PanelSectionRow><div role="alert">{error}</div></PanelSectionRow>}
        {!otherItems && !error && <PanelSectionRow>Проверяем файлы…</PanelSectionRow>}
        {otherItems?.length === 0 && !error && <PanelSectionRow>Других временных файлов и остатков нет.</PanelSectionRow>}
        {otherItems?.map((item) => row(item, item.appid ? byId.get(item.appid) : undefined))}
        <PanelSectionRow>
          <ButtonItem layout="below" disabled={cleaning} onClick={() => void updateStorage()}>
            Проверить место
          </ButtonItem>
        </PanelSectionRow>
      </PanelSection>
    </>
  );
}
