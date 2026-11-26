import { definePlugin, routerHook } from "@decky/api";
import { PanelSection, PanelSectionRow, staticClasses } from "@decky/ui";
import React, { useEffect } from "react";
import { LuMicVocal } from "react-icons/lu";
import { closeLibraryDialog, LibraryVoiceovers } from "./LibraryVoiceovers";
import { closeRemovalDialog, InstalledVoiceover } from "./VoiceoverControls";
import { StoragePanel } from "./StoragePanel";
import { disposeVoiceovers, refreshOperation, refreshVoiceovers, useVoiceovers } from "./voiceovers";

function Content() {
  const { games, loadError } = useVoiceovers();
  const installed = games?.filter((game) => game.installed);
  useEffect(() => {
    void refreshVoiceovers();
    void refreshOperation();
  }, []);

  return (
    <>
    <PanelSection title="Установленные озвучки">
      {loadError && <PanelSectionRow><div role="alert">{loadError}</div></PanelSectionRow>}
      {!games && !loadError && <PanelSectionRow>Проверяем библиотеку Steam…</PanelSectionRow>}
      {installed?.length === 0 && !loadError && (
        <PanelSectionRow>Установленных озвучек пока нет.</PanelSectionRow>
      )}
      {installed?.map((game) => <InstalledVoiceover key={game.appid} game={game} />)}
    </PanelSection>
    <StoragePanel />
    </>
  );
}

export default definePlugin(() => {
  const component = "GameVoiceoversLibrary";
  routerHook.addGlobalComponent(component, LibraryVoiceovers);
  return {
    name: "Game Voiceovers",
    titleView: <div className={staticClasses.Title}>Озвучки игр</div>,
    content: <Content />,
    icon: <LuMicVocal />,
    onDismount: () => {
      closeLibraryDialog();
      closeRemovalDialog();
      disposeVoiceovers();
      routerHook.removeGlobalComponent(component);
    },
  };
});
