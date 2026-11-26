import { appActionButtonClasses, DialogButton, DialogHeader, findSP, ModalRoot, PanelSection, Router, showModal } from "@decky/ui";
import React, { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { FaVolumeUp } from "react-icons/fa";
import { IoInformationCircleSharp, IoWarningSharp } from "react-icons/io5";
import { phaseLabels, VoiceoverControls } from "./VoiceoverControls";
import {
  type Game, isOperationActive, packageSize, refreshOperation, refreshVoiceovers, transferProgress,
  type VoiceoverOperation, useVoiceovers,
} from "./voiceovers";

type LibraryPage = { appid?: string; actions?: Element };
const gameRoute = /^\/(?:routes\/)?library\/app\/([1-9][0-9]{0,11})\/?$/;
const badgeSlot = "data-game-voiceovers-slot";
const libraryPollInterval = 30_000;
const libraryPollJitter = 5_000;
let libraryDialog: { appid: string; modal: ReturnType<typeof showModal> } | undefined;

export function closeLibraryDialog() {
  libraryDialog?.modal.Close();
  libraryDialog = undefined;
}

function useLibraryPage() {
  const [page, setPage] = useState<LibraryPage>({});

  useEffect(() => {
    function updatePage() {
      const appid = gameRoute.exec(window.location.pathname)?.[1];
      const playClass = appActionButtonClasses?.PlayButtonContainer;
      const browser = appid && (Router?.WindowStore?.GamepadUIMainWindowInstance?.BrowserWindow ?? findSP());
      const play = browser && playClass ? browser.document.getElementsByClassName(playClass)[0] : undefined;
      const right = play?.parentElement?.parentElement?.lastElementChild;
      const actions = right && play && !right.contains(play) && right.querySelector('[role="button"]')
        ? right
        : undefined;
      setPage((current) => current.appid === appid && current.actions === actions ? current : { appid, actions });
    }

    // Steam can replace the Play bar after loading game data on the same route.
    updatePage();
    const timer = window.setInterval(updatePage, 400);
    return () => window.clearInterval(timer);
  }, []);

  return page;
}

function useBadgeSlot(actions: Element | undefined) {
  const [slot, setSlot] = useState<HTMLDivElement>();

  useEffect(() => {
    if (!actions) return;

    const container = actions.ownerDocument.createElement("div");
    container.setAttribute(badgeSlot, "");
    Object.assign(container.style, {
      order: "-1",
      display: "flex",
      alignSelf: "stretch",
      width: "max-content",
      flexShrink: "0",
      marginInlineEnd: "10px",
    });

    // Steam can mount the global component twice during a library transition.
    const claimSlot = () => {
      if (actions.querySelector(`:scope > [${badgeSlot}]`)) return;
      actions.prepend(container);
      setSlot(container);
    };

    const observer = new MutationObserver(claimSlot);
    observer.observe(actions, { childList: true });
    claimSlot();
    return () => {
      observer.disconnect();
      container.remove();
    };
  }, [actions]);

  return slot?.parentElement === actions ? slot : undefined;
}

function LibraryDialog({ appid, closeModal }: { appid: string; closeModal?: () => void }) {
  const { games, loadError } = useVoiceovers();
  const game = games?.find((entry) => entry.appid === appid);
  useEffect(() => {
    void refreshVoiceovers();
    void refreshOperation();
  }, []);

  return (
    <ModalRoot closeModal={closeModal}>
      <DialogHeader>Озвучка · {game?.title ?? "Steam"}</DialogHeader>
      <PanelSection>
        {loadError && <div role="alert">{loadError}</div>}
        {game && <VoiceoverControls key={appid} game={game} />}
      </PanelSection>
      <DialogButton onClick={closeModal}>Закрыть</DialogButton>
    </ModalRoot>
  );
}

function openLibraryDialog(game: Game) {
  closeLibraryDialog();
  const modal = showModal(<LibraryDialog appid={game.appid} />, undefined, {
    strTitle: "Озвучка · " + game.title,
    bNeverPopOut: true,
    fnOnClose: () => { if (libraryDialog?.modal === modal) libraryDialog = undefined; },
  });
  libraryDialog = { appid: game.appid, modal };
}

function LibraryBadge({ game, operation }: { game: Game; operation?: VoiceoverOperation }) {
  if (operation?.target && isOperationActive(operation)) {
    const progress = transferProgress(operation);
    const label = [phaseLabels[operation.phase], progress.percent == null ? null : `${progress.percent}%`,
      progress.speed, progress.size, progress.remaining && `осталось ${progress.remaining}`].filter(Boolean).join(" · ");
    return (
      <DialogButton focusable aria-label={label} onClick={() => openLibraryDialog(game)}
        style={{ display: "flex", alignItems: "center", gap: 8, paddingInline: 12, minHeight: 0, minWidth: 0 }}>
        <svg aria-hidden="true" width="22" height="22" viewBox="0 0 24 24" style={{ flexShrink: 0 }}>
          <circle cx="12" cy="12" r="9" fill="none" stroke="currentColor" strokeWidth="2" opacity=".3" />
          <circle cx="12" cy="12" r="9" fill="none" stroke="#83d7dd" strokeWidth="2"
            pathLength="100" strokeDasharray={`${progress.percent ?? 0} 100`} transform="rotate(-90 12 12)" />
        </svg>
        <span title={label} style={{ fontSize: 13, lineHeight: 1.2, textAlign: "left", minWidth: 0 }}>
          <span style={{ display: "block" }}>
            {phaseLabels[operation.phase]}{progress.percent != null && ` · ${progress.percent}%`}
            {progress.speed && ` · ${progress.speed}`}
          </span>
          <span style={{ display: "block", opacity: .75 }}>
            {progress.size}{progress.remaining && ` · осталось ${progress.remaining}`}
          </span>
        </span>
      </DialogButton>
    );
  }
  const installed = !game.interrupted && !game.outdated && Boolean(game.installed);
  const statusOnly = !game.installed && !game.interrupted && !game.options.length;
  const Icon = game.interrupted ? IoWarningSharp
    : game.outdated || statusOnly ? IoInformationCircleSharp : FaVolumeUp;
  let title = "Озвучка доступна";
  if (game.interrupted) title = "Нужен откат озвучки";
  else if (game.outdated) title = "Совместимость не подтверждена";
  else if (installed) title = game.installedVendor || "Озвучка установлена";
  else if (statusOnly || game.catalogStatus?.state === "working") {
    title = game.catalogStatus?.label ?? game.editionNotice?.label ?? "Озвучка пока недоступна";
  }
  else if (game.gameInstalled && !game.defaultOption) title = "Озвучка для другой сборки";

  const version = installed ? game.installedRelease : null;
  const size = installed && game.installedStorage ? packageSize(game.installedStorage.installedBytes) : null;
  const accessibleLabel = installed
    ? ["Озвучка установлена", game.installedVendor, version, size].filter(Boolean).join(" · ")
    : title;

  return (
    <DialogButton
      focusable
      aria-label={accessibleLabel}
      style={{
        display: "flex", alignItems: "center", justifyContent: "center", padding: 0,
        width: "max-content", minWidth: "max-content", minHeight: 0,
      }}
      onClick={() => openLibraryDialog(game)}
    >
      <span style={{
        display: "inline-flex", alignItems: "center", flexShrink: 0, paddingInline: 16,
        whiteSpace: "nowrap", fontSize: 16, fontWeight: 500, lineHeight: 1.2, opacity: statusOnly ? 0.78 : 1,
      }}>
        <span aria-hidden="true" style={{
          position: "relative", display: "inline-flex", flexShrink: 0, width: installed ? 28 : 22, height: 22,
          marginInlineEnd: 10,
        }}>
          <Icon size={22} />
          {installed && (
            <span style={{
              position: "absolute", insetInlineEnd: 0, insetBlockEnd: -3, display: "grid", placeItems: "center",
              width: 15, height: 15, borderRadius: "50%", backgroundColor: "#81dbac", color: "#13382a",
              boxShadow: "0 0 0 1px #252d34",
            }}>
              <svg width={11} height={11} viewBox="0 0 12 12" fill="none"
                style={{ display: "block", transform: "translate(-0.5px, 1px)" }}>
                <path d="m2.75 5.9 2 2 4.5-4.5" stroke="currentColor" strokeWidth={2}
                  strokeLinecap="round" strokeLinejoin="round" />
              </svg>
            </span>
          )}
        </span>
        <span title={installed ? title : undefined} style={installed ? {
          overflow: "hidden", textOverflow: "ellipsis", maxInlineSize: "clamp(7rem, 22vw, 17rem)",
        } : undefined}>
          {title}
        </span>
        {version && (
          <span title={version} style={{
            marginInlineStart: 6, opacity: 0.75, maxInlineSize: "12ch", overflow: "hidden", textOverflow: "ellipsis",
          }}>
            {version}
          </span>
        )}
        {size && <span style={{ marginInlineStart: 6, opacity: 0.75 }}>· {size}</span>}
      </span>
    </DialogButton>
  );
}

export function LibraryVoiceovers() {
  const { appid, actions } = useLibraryPage();
  const { games, operation } = useVoiceovers();
  const game = games?.find((entry) => entry.appid === appid);
  const slot = useBadgeSlot(game ? actions : undefined);

  useEffect(() => {
    if (appid && libraryDialog && libraryDialog.appid !== appid) closeLibraryDialog();
    if (!appid) return;
    void refreshVoiceovers();
    // Spread local refreshes across clients even when Steam opens the library at the same time.
    const cadence = libraryPollInterval + (2 * Math.random() - 1) * libraryPollJitter;
    const timer = window.setInterval(() => void refreshVoiceovers(), cadence);
    return () => window.clearInterval(timer);
  }, [appid]);
  useEffect(() => { void refreshOperation(); }, []);

  if (!game || !slot) return null;
  return createPortal(<LibraryBadge game={game} operation={operation?.appid === game.appid ? operation : undefined} />, slot);
}
