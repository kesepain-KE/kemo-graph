/// <reference types="vite/client" />
import {} from "react";

declare module "react" {
  interface HTMLAttributes<T> {
    inert?: boolean | "";
  }
}
