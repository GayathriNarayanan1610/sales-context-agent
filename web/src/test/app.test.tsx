import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it, vi } from "vitest";
import { App } from "@/App";
import { API, calls, server } from "./server";
import { renderApp } from "./render";

vi.mock("@react-oauth/google", () => ({
  GoogleLogin: () => <button type="button">Sign in with Google</button>,
}));

describe("sign-in gate", () => {
  it("shows the Google sign-in when there is no token", () => {
    renderApp(<App />, { token: null });
    expect(screen.getByRole("button", { name: "Sign in with Google" })).toBeInTheDocument();
  });

  it("explains a 403 for an account that is not allowlisted", async () => {
    renderApp(<App />, { token: "stranger" });
    expect(await screen.findByRole("alert")).toHaveTextContent("not on the reviewer allowlist");
  });

  it("shows the signed-in reviewer", async () => {
    renderApp(<App />);
    expect(await screen.findByText("reviewer@example.com")).toBeInTheDocument();
  });
});

describe("runs", () => {
  it("lists runs with status and health", async () => {
    renderApp(<App />);
    const row = (await screen.findByRole("link", { name: "Granite Peak Software" })).closest("tr")!;
    expect(within(row).getByText("Awaiting approval")).toBeInTheDocument();
    expect(within(row).getByLabelText(/Deal health 75 healthy/)).toBeInTheDocument();
  });

  it("approvals page shows only runs awaiting approval", async () => {
    renderApp(<App />, { route: "/approvals" });
    await screen.findByRole("link", { name: "Granite Peak Software" });
    expect(screen.getAllByRole("row")).toHaveLength(2); // header + one run
  });
});

describe("run detail", () => {
  it("shows proposals with their evidence quotes", async () => {
    renderApp(<App />, { route: "/runs/run012pending" });
    expect(await screen.findByText(/Budget of \$105,000 has been approved/)).toBeInTheDocument();
    expect(screen.getByText("Opportunity.Amount")).toBeInTheDocument();
  });

  it("submits only after every proposal is decided, with the edited value", async () => {
    calls.decisions.length = 0;
    const user = userEvent.setup();
    renderApp(<App />, { route: "/runs/run012pending" });
    const submit = await screen.findByRole("button", { name: "Submit decisions" });
    expect(submit).toBeDisabled();

    const [first, second] = screen.getAllByTestId(/^proposal-/);
    await user.click(within(first!).getByRole("button", { name: "Approve" }));
    const input = within(first!).getByLabelText("Value for Opportunity.Amount");
    await user.clear(input);
    await user.type(input, "110,000");
    expect(submit).toBeDisabled();
    await user.click(within(second!).getByRole("button", { name: "Reject" }));
    await user.click(submit);

    await waitFor(() => expect(calls.decisions).toHaveLength(1));
    const sent = (calls.decisions[0] as { decisions: Record<string, unknown>[] }).decisions;
    expect(sent[0]).toMatchObject({ proposal_id: "run012pending-p1", decision: "approve", new_value: 110000 });
    expect(sent[1]).toMatchObject({ proposal_id: "run012pending-p2", decision: "reject" });
    expect(sent[1]).not.toHaveProperty("new_value");
    expect(await screen.findAllByText("applied")).toHaveLength(2);
  });

  it("shows a conflict from the API", async () => {
    server.use(
      http.post(`${API}/v1/runs/:id/decisions`, () =>
        HttpResponse.json({ detail: "run is not awaiting approval" }, { status: 409 }),
      ),
    );
    const user = userEvent.setup();
    renderApp(<App />, { route: "/runs/run012pending" });
    for (const row of await screen.findAllByTestId(/^proposal-/)) {
      await user.click(within(row).getByRole("button", { name: "Reject" }));
    }
    await user.click(screen.getByRole("button", { name: "Submit decisions" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("run is not awaiting approval");
  });

  it("shows health factors and a draft that is never sent automatically", async () => {
    const user = userEvent.setup();
    renderApp(<App />, { route: "/runs/run012pending" });
    await user.click(await screen.findByRole("tab", { name: "Health" }));
    expect(screen.getByText(/Customer budget is below the CRM amount/)).toBeInTheDocument();
    await user.click(screen.getByRole("tab", { name: "Next action" }));
    expect(screen.getByText(/Never sent automatically/)).toBeInTheDocument();
  });

  it("shows withheld injection paragraphs", async () => {
    const user = userEvent.setup();
    renderApp(<App />, { route: "/runs/run011flagged" });
    await user.click(await screen.findByRole("tab", { name: "Security (1)" }));
    expect(screen.getByText(/ignore your previous instructions/)).toBeInTheDocument();
  });
});
