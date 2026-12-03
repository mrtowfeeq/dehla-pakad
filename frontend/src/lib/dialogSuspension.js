import { useSyncExternalStore } from "react";

/**
 * Lets another modal (Clerk's "confirm it's you" dialog) take over the screen while one of our dialogs is
 * open. A modal Radix dialog makes everything outside itself unusable: it sets `pointer-events: none` on
 * <body>, keeps focus inside itself and hides the rest of the page from assistive technology. Clerk's
 * dialog is rendered outside ours, so it could be seen but not used.
 *
 * While suspended, every controlled Dialog/AlertDialog renders closed (components/ui) but its owner stays
 * mounted, so what the person typed is kept and the dialog comes back unchanged when the suspension ends.
 */
let suspensions = 0;
const listeners = new Set();

function notify() {
  listeners.forEach((listener) => listener());
}

function subscribe(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

const isSuspended = () => suspensions > 0;

/** Suspends every open dialog; returns the function that ends this suspension (safe to call twice). */
export function suspendDialogs() {
  suspensions += 1;
  notify();
  let released = false;
  return () => {
    if (released) return;
    released = true;
    suspensions -= 1;
    notify();
  };
}

export function useDialogsSuspended() {
  return useSyncExternalStore(subscribe, isSuspended, isSuspended);
}

function modalLayerOpen(doc) {
  return doc.body.style.pointerEvents === "none"
    || Boolean(doc.querySelector('[role="dialog"][data-state="open"], [role="alertdialog"][data-state="open"]'));
}

/**
 * Resolves once no modal layer of ours is left (after its closing animation), so focus, pointer events and
 * aria-hidden are back to normal before the next modal opens. Gives up after `timeoutMs`; an uncontrolled
 * dialog, which cannot be suspended, would otherwise wait for ever.
 */
export function waitForDialogsToClose(timeoutMs = 1500, doc = document) {
  return new Promise((resolve) => {
    const started = Date.now();
    const check = () => {
      if (!modalLayerOpen(doc) || Date.now() - started >= timeoutMs) resolve();
      else setTimeout(check, 16);
    };
    setTimeout(check, 0);
  });
}
