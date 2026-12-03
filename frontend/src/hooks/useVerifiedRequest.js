import { useCallback } from "react";
import { useReverification } from "@clerk/react";
import { reverificationHint } from "@/lib/adminAccess";
import { suspendDialogs, waitForDialogsToClose } from "@/lib/dialogSuspension";

/**
 * Sends a sensitive admin request. When the server answers that a recent sign-in is required, Clerk's
 * own "confirm it's you" dialog opens; after the user confirms, Clerk sends the request exactly once more
 * (same request, fresh session token). Cancelling rejects with code "reverification_cancelled" and sends
 * nothing more.
 *
 * Our own confirmation dialogs are modal: while one is open, nothing outside it can be clicked, focused
 * or read by assistive technology, and Clerk's dialog is outside it. So before Clerk's dialog opens, every
 * open dialog is suspended (rendered closed, its contents kept) and we wait until it has really closed;
 * when verification ends, however it ends, the dialog comes back as it was.
 */
export function useVerifiedRequest(api) {
  const fetcher = useCallback(async (reverification, config, attempt) => {
    try {
      // After a confirmation the cached token still carries the old sign-in age.
      const { data } = await api.request({ ...config, freshToken: reverification !== undefined });
      return data;
    } catch (error) {
      const hint = reverificationHint(error);
      if (!hint) throw error;
      if (reverification === undefined && !attempt.release) {
        attempt.release = suspendDialogs();
        await waitForDialogsToClose();
      }
      return hint;
    }
  }, [api]);
  const verified = useReverification(fetcher, { passReverificationResult: true });
  return useCallback(async (config) => {
    const attempt = { release: null };
    try {
      const result = await verified(config, attempt);
      if (result?.clerk_error) throw new Error("Your sign-in could not be confirmed. Sign in again and retry.");
      return result;
    } finally {
      attempt.release?.();
    }
  }, [verified]);
}
