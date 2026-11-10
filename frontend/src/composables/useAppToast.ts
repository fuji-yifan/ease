import { useToast } from "vuestic-ui";

const BASE = { position: "top-right", duration: 3200 } as const;

export function useAppToast() {
  const { notify } = useToast();

  return {
    success: (message: string) => notify({ message, color: "success", ...BASE }),
    error: (message: string) => notify({ message, color: "danger", ...BASE }),
    warning: (message: string) => notify({ message, color: "warning", ...BASE }),
    info: (message: string) => notify({ message, color: "info", ...BASE }),
  };
}
