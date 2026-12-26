/*
 * Heatflask -- Copyright (C) 2016-2026 Efrem Rensi
 * SPDX-License-Identifier: AGPL-3.0-or-later
 * This file is part of Heatflask. See /LICENSE for terms.
 */
/*
 * StartupError -- says so on the page when the map page can't start.
 *
 * Without this a failure is a blank page. The usual one is a browser with no
 * WebGL 2, which can happen to one that had it yesterday: Chrome turns its GPU
 * off for the rest of the session after the GPU process crashes three times,
 * so reloading doesn't help there but restarting the browser does.
 */

import { GPUInitializationError } from "maplibre-gl"
import { Dialog } from "./Dialog"
import { t } from "./i18n"

export function showStartupError(err: unknown): void {
  const dialog = new Dialog(document.getElementById("map"))

  if (err instanceof GPUInitializationError) {
    dialog.title(t("startup.noWebGL")).content(t("startup.noWebGLHelp")).show()
    return
  }

  dialog.title(t("startup.failed"))
  // textContent: an error message can quote anything
  const detail = document.createElement("p")
  detail.textContent = err instanceof Error ? err.message : String(err)
  const reload = document.createElement("button")
  reload.type = "button"
  reload.className = "btn btn-a btn-sm smooth"
  reload.textContent = t("update.reload")
  reload.addEventListener("click", () => window.location.reload())
  dialog.getContainer().querySelector(".content").append(detail, reload)
  dialog.show()
}
