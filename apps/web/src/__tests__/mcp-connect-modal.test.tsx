import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

const tokenClientMocks = vi.hoisted(() => ({
  listApiTokens: vi.fn(),
  createApiToken: vi.fn(),
  revokeApiToken: vi.fn(),
}));

const clipboardMock = vi.hoisted(() => ({
  copyTextToClipboard: vi.fn().mockResolvedValue(true),
}));

vi.mock("../lib/projects-client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../lib/projects-client")>();
  return {
    ...actual,
    listApiTokens: tokenClientMocks.listApiTokens,
    createApiToken: tokenClientMocks.createApiToken,
    revokeApiToken: tokenClientMocks.revokeApiToken,
  };
});

vi.mock("../lib/clipboard", () => ({
  copyTextToClipboard: clipboardMock.copyTextToClipboard,
}));

import AccountMenu from "../components/AccountMenu";
import type { AuthUserResponse } from "../components/types";

const GITHUB_USER: AuthUserResponse = {
  authenticated: true,
  user_id: "usr_alice",
  role: "user",
  scopes: ["sessions", "terminal"],
  csrf_token: "csrf-alice",
  username: "alice",
  display_name: "Alice Dev",
  auth_provider: "github",
};

describe("AccountMenu & McpConnectModal", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("opens MCP connect modal, creates a PAT, shows MCP config snippet, and revokes tokens", async () => {
    tokenClientMocks.listApiTokens.mockResolvedValue({
      items: [
        {
          id: "pat_old",
          name: "Windsurf",
          prefix: "bb_pat_oldpre01",
          created_at: "2026-12-10T10:00:00Z",
          last_used_at: null,
          is_revoked: false,
        },
      ],
    });
    tokenClientMocks.createApiToken.mockResolvedValue({
      token: "bb_pat_secret999888777",
      item: {
        id: "pat_new",
        name: "Cursor IDE",
        prefix: "bb_pat_secret99",
        created_at: "2026-12-13T12:00:00Z",
        last_used_at: null,
        is_revoked: false,
      },
    });
    tokenClientMocks.revokeApiToken.mockResolvedValue({ items: [] });

    render(<AccountMenu user={GITHUB_USER} onLogout={vi.fn()} />);

    fireEvent.click(screen.getByRole("button", { name: /account menu for @alice/i }));
    fireEvent.click(screen.getByRole("menuitem", { name: /connect ai agent \(mcp\)/i }));

    await waitFor(() => {
      expect(screen.getByRole("dialog")).toBeTruthy();
      expect(screen.getByText("Windsurf")).toBeTruthy();
    });

    const input = screen.getByLabelText(/create personal access token/i) as HTMLInputElement;
    fireEvent.change(input, { target: { value: "Cursor IDE" } });
    fireEvent.click(screen.getByRole("button", { name: /generate token/i }));

    await waitFor(() => {
      expect(tokenClientMocks.createApiToken).toHaveBeenCalledWith("Cursor IDE");
      expect(screen.getByText("bb_pat_secret999888777")).toBeTruthy();
    });

    // Config JSON updates to include the newly created token and endpoint path
    const pre = document.querySelector("pre");
    expect(pre?.textContent).toContain("/mcp");
    expect(pre?.textContent).toContain("Bearer bb_pat_secret999888777");

    // Copy JSON button works
    fireEvent.click(screen.getByRole("button", { name: /copy json/i }));
    expect(clipboardMock.copyTextToClipboard).toHaveBeenCalledTimes(1);

    // Revoke existing token
    const revokeBtns = screen.getAllByRole("button", { name: /^revoke$/i });
    fireEvent.click(revokeBtns[0]);
    await waitFor(() => {
      expect(tokenClientMocks.revokeApiToken).toHaveBeenCalled();
    });
  });
});
