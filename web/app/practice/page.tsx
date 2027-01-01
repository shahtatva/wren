import type { Metadata } from "next";
import { PracticePage } from "./practice";

export const metadata: Metadata = {
  title: "Practice",
};

export default function Page() {
  return <PracticePage />;
}
