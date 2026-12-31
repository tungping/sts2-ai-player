using System;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using MegaCrit.Sts2.Core.Saves;
using MegaCrit.Sts2.Core.Saves.Runs;
using MegaCrit.Sts2.Core.Localization.DynamicVars;
using MegaCrit.Sts2.Core.Entities.Save;
using MegaCrit.Sts2.Core.Models.Powers;
using MegaCrit.Sts2.Core.Models.Relics;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Commands;
using MegaCrit.Sts2.Core.CardSelection;
using MegaCrit.Sts2.Core.Context;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Creatures;
using MegaCrit.Sts2.Core.HoverTips;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Entities.Potions;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.MonsterMoves.Intents;
using MegaCrit.Sts2.Core.MonsterMoves.MonsterMoveStateMachine;
using MegaCrit.Sts2.Core.Entities.Merchant;
using MegaCrit.Sts2.Core.Entities.RestSite;
using MegaCrit.Sts2.Core.Events;
using MegaCrit.Sts2.Core.Models.Events;
using MegaCrit.Sts2.Core.Nodes.Events;
using MegaCrit.Sts2.Core.Nodes.Events.Custom;
using MegaCrit.Sts2.Core.Nodes.Events.Custom.CrystalSphere;
using MegaCrit.Sts2.Core.Nodes.GodotExtensions;
using MegaCrit.Sts2.Core.Map;
using MegaCrit.Sts2.Core.Nodes.Cards;
using MegaCrit.Sts2.Core.Nodes.Cards.Holders;
using MegaCrit.Sts2.Core.Nodes.Combat;
using MegaCrit.Sts2.Core.Nodes.CommonUi;
using MegaCrit.Sts2.Core.Nodes.Rooms;
using MegaCrit.Sts2.Core.Nodes.RestSite;
using MegaCrit.Sts2.Core.Nodes.Rewards;
using MegaCrit.Sts2.Core.Nodes.Screens;
using MegaCrit.Sts2.Core.Nodes.Screens.CardSelection;
using MegaCrit.Sts2.Core.Nodes.Screens.Map;
using MegaCrit.Sts2.Core.Nodes.Relics;
using MegaCrit.Sts2.Core.Nodes.Screens.Overlays;
using MegaCrit.Sts2.Core.Nodes.Screens.Shops;
using MegaCrit.Sts2.Core.Nodes.Screens.TreasureRoomRelic;
using MegaCrit.Sts2.Core.Rewards;
using MegaCrit.Sts2.Core.Models.Monsters;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Models.RelicPools;
using MegaCrit.Sts2.Core.Nodes.Screens.CharacterSelect;
using MegaCrit.Sts2.Core.Nodes.Screens.MainMenu;
using MegaCrit.Sts2.Core.Nodes.Screens.DailyRun;
using MegaCrit.Sts2.Core.Nodes.Screens.CustomRun;
using MegaCrit.Sts2.Core.Nodes.Screens.Blitz;
using MegaCrit.Sts2.Core.Nodes.Screens.Dread;
using MegaCrit.Sts2.Core.Multiplayer;
using MegaCrit.Sts2.Core.Multiplayer.Game;
using MegaCrit.Sts2.Core.Multiplayer.Game.Lobby;
using MegaCrit.Sts2.Core.Entities.Multiplayer;
using MegaCrit.Sts2.Core.Platform;
using MegaCrit.Sts2.Core.Platform.Steam;
using MegaCrit.Sts2.Core.Helpers;
using MegaCrit.Sts2.Core.Nodes.Screens.GameOverScreen;
using MegaCrit.Sts2.Core.Nodes.Screens.Timeline;
using MegaCrit.Sts2.Core.Nodes.Screens.Settings;
using MegaCrit.Sts2.Core.Nodes.Screens.ProfileScreen;
using Godot;

namespace STS2_MCP;

public static partial class McpMod
{
    private static Dictionary<string, object?> BuildGameState()
    {
        if (IsMultiplayerRun())
        {
            return new Dictionary<string, object?>
            {
                ["state_type"] = "error",
                ["error"] = "Multiplayer run is active. Use /api/v1/multiplayer instead."
            };
        }

        var result = new Dictionary<string, object?>();
        var tree = (Godot.Engine.GetMainLoop()) as SceneTree;

        if (tree?.Root != null)
        {
            var ftueState = BuildVisibleFtueState(tree.Root);
            if (ftueState != null)
                return ftueState;
        }

        if (!RunManager.Instance.IsInProgress)
        {
            result["state_type"] = "menu";

            // Detect which menu screen is active (sub-screens prioritized over parent menus)
            if (tree?.Root != null)
            {
                // Sub-screens first (aligned with ExecuteMenuSelect priority)
                // 1. Timeline screen
                var timelineScreen = FindFirst<NTimelineScreen>(tree.Root);
                if (timelineScreen != null && IsNodeVisible(timelineScreen))
                {
                    result["menu_screen"] = "timeline";
                    result["message"] = "Timeline screen.";
                    result["options"] = new List<Dictionary<string, object?>>
                    {
                        new() { ["name"] = "advance", ["enabled"] = true },
                        new() { ["name"] = "back", ["enabled"] = true }
                    };

                    // Read epochs from ProgressState (stable, not hover-dependent)
                    try
                    {
                        var progress = SaveManager.Instance?.Progress;
                        if (progress != null)
                        {
                            var epochList = new List<Dictionary<string, object?>>();
                            var revealedCount = 0;
                            var obtainedCount = 0;
                            var lockedCount = 0;
                            var noSlotCount = 0;
                            foreach (var epoch in progress.Epochs)
                            {
                                var eraName = epoch.Id;
                                var state = epoch.State.ToString();
                                // Clean up ID to readable name
                                var name = System.Text.RegularExpressions.Regex.Replace(eraName, @"(\d+)$", "");
                                name = System.Text.RegularExpressions.Regex.Replace(name, @"(?<=[a-z])(?=[A-Z])", " ");

                                switch (epoch.State)
                                {
                                    case EpochState.Revealed:
                                        revealedCount++;
                                        break;
                                    case EpochState.Obtained:
                                    case EpochState.ObtainedNoSlot:
                                        obtainedCount++;
                                        break;
                                    case EpochState.NotObtained:
                                        lockedCount++;
                                        break;
                                    case EpochState.NoSlot:
                                        noSlotCount++;
                                        break;
                                }

                                epochList.Add(new Dictionary<string, object?>
                                {
                                    ["id"] = eraName,
                                    ["name"] = name,
                                    ["state"] = state,
                                    ["obtained"] = epoch.ObtainDate
                                });
                            }

                            result["epochs"] = epochList;
                            result["total_slots"] = epochList.Count;
                            result["completed_count"] = revealedCount;
                            result["revealed_count"] = revealedCount;
                            result["obtained_unrevealed_count"] = obtainedCount;
                            result["locked_count"] = lockedCount;
                            result["no_slot_count"] = noSlotCount;
                        }
                    }
                    catch { }
                }
                // 2. Custom run screen
                else if (FindFirst<NCustomRunScreen>(tree.Root) is { } customScreen && IsNodeVisible(customScreen))
                {
                    result["menu_screen"] = "custom_run";
                    result["message"] = "Custom run screen.";
                    var cOpts = new List<Dictionary<string, object?>>();
                    PopulateLobbyCharacterOptions(result, customScreen, cOpts);
                    var rndBtn = GetInstanceFieldValue(customScreen, "_randomizeButton") as NClickableControl;
                    bool canRnd = rndBtn != null && IsNodeVisible(rndBtn) && rndBtn.IsEnabled;
                    result["random_character_unlocked"] = canRnd;
                    if (canRnd)
                        cOpts.Add(new Dictionary<string, object?> { ["name"] = "RANDOM_CHARACTER", ["enabled"] = true });
                    AddMenuOptionIfVisible(cOpts, customScreen, "_confirmButton", "embark");
                    AddMenuOptionIfVisible(cOpts, customScreen, "_confirmButton", "confirm");
                    AddMenuOptionIfVisible(cOpts, customScreen, "_backButton", "back");
                    if (cOpts.Count > 0) result["options"] = cOpts;
                    try
                    {
                        var cLobby = customScreen.Lobby;
                        if (cLobby != null)
                        {
                            result["ascension"] = cLobby.Ascension;
                            result["max_ascension"] = cLobby.MaxAscension;
                            result["game_mode"] = "custom";
                        }
                    }
                    catch { }
                }
                // 3. Blitz run screen
                else if (FindFirst<NBlitzScreen>(tree.Root) is { } blitzScreen && IsNodeVisible(blitzScreen))
                {
                    AddBlitzMenuState(result, blitzScreen);
                }
                // 4. Dread run screen
                else if (FindFirst<NDreadScreen>(tree.Root) is { } dreadScreen && IsNodeVisible(dreadScreen))
                {
                    AddDreadMenuState(result, dreadScreen);
                }
                // 5. Daily run screen
                else if (FindFirst<NDailyRunScreen>(tree.Root) is { } dailyScreen && IsNodeVisible(dailyScreen))
                {
                    result["menu_screen"] = "daily_run";
                    result["message"] = "Daily run screen.";
                    var dOpts = new List<Dictionary<string, object?>>();
                    AddMenuOptionIfVisible(dOpts, dailyScreen, "_embarkButton", "embark");
                    AddMenuOptionIfVisible(dOpts, dailyScreen, "_embarkButton", "confirm");
                    AddMenuOptionIfVisible(dOpts, dailyScreen, "_backButton", "back");
                    if (dOpts.Count > 0) result["options"] = dOpts;
                }
                // 6. Multiplayer join friend screen
                else if (FindFirst<NJoinFriendScreen>(tree.Root) is { } joinScreen && IsNodeVisible(joinScreen))
                {
                    AddMultiplayerJoinMenuState(result, joinScreen);
                }
                // 7. Multiplayer load lobby
                else if (FindFirst<NMultiplayerLoadGameScreen>(tree.Root) is { } loadLobby && IsNodeVisible(loadLobby))
                {
                    AddMultiplayerLoadLobbyMenuState(result, loadLobby);
                }
                // 8. Character select screen
                else if (FindFirst<NCharacterSelectScreen>(tree.Root) is { } charSelect && IsNodeVisible(charSelect))
                {
                    AddCharacterSelectMenuState(result, charSelect);
                }
                // 9. Compendium screen
                else if (FindFirst<NCompendiumSubmenu>(tree.Root) is { } compendiumSubmenu && IsNodeVisible(compendiumSubmenu))
                {
                    result["menu_screen"] = "compendium";
                    result["message"] = "Compendium screen.";
                    result["options"] = new List<Dictionary<string, object?>>
                    {
                        new() { ["name"] = "back", ["enabled"] = true }
                    };
                }
                // 10. Settings screen
                else if (FindFirst<NSettingsScreen>(tree.Root) is { } settingsScreen && IsNodeVisible(settingsScreen))
                {
                    result["menu_screen"] = "settings";
                    result["message"] = "Settings screen.";
                    result["options"] = new List<Dictionary<string, object?>>
                    {
                        new() { ["name"] = "back", ["enabled"] = true }
                    };
                }
                // 11. Profile select screen
                else if (FindFirst<NProfileScreen>(tree.Root) is { } profileScreen && IsNodeVisible(profileScreen))
                {
                    result["menu_screen"] = "profile_select";
                    result["message"] = "Profile select screen.";
                    result["current_profile_id"] = SaveManager.Instance?.CurrentProfileId;

                    var options = new List<Dictionary<string, object?>>();
                    var buttons = GetInstanceFieldValue(profileScreen, "_profileButtons") as System.Collections.IEnumerable;
                    if (buttons != null)
                    {
                        foreach (var btn in buttons)
                        {
                            var btnId = GetInstanceFieldValue(btn, "_profileId");
                            if (btnId is int id)
                            {
                                var enabled = btn.GetType().GetProperty("IsEnabled")?.GetValue(btn) as bool?;
                                options.Add(new Dictionary<string, object?>
                                {
                                    ["name"] = $"profile_{id}",
                                    ["enabled"] = enabled ?? true
                                });
                            }
                        }
                    }

                    var backBtn = GetInstanceFieldValue(profileScreen, "_backButton")
                        ?? FindFirst<NBackButton>(profileScreen);
                    if (backBtn is NClickableControl backClickable && IsNodeVisible(backClickable))
                    {
                        options.Add(new Dictionary<string, object?>
                        {
                            ["name"] = "back",
                            ["enabled"] = backClickable.IsEnabled
                        });
                    }

                    if (options.Count > 0)
                        result["options"] = options;
                }
                // General parent menus (checked only if no sub-screen is open)
                // 12. Singleplayer submenu
                else if (FindFirst<NSingleplayerSubmenu>(tree.Root) is { } spSubmenu && IsNodeVisible(spSubmenu))
                {
                    result["menu_screen"] = "singleplayer";
                    result["message"] = "Select game mode.";

                    var modeOptions = new List<Dictionary<string, object?>>();
                    var unlockedModes = new List<string>();
                    var modeFields = new[]
                    {
                        ("_standardButton", "standard"),
                        ("_dailyButton", "daily"),
                        ("_customButton", "custom"),
                        ("_blitzButton", "blitz"),
                        ("_dreadButton", "dread")
                    };
                    foreach (var (fieldName, label) in modeFields)
                    {
                        try
                        {
                            var btn = GetInstanceFieldValue(spSubmenu, fieldName);
                            if (btn is Control ctrl && IsNodeVisible(ctrl))
                            {
                                var isEnabled = btn.GetType().GetProperty("IsEnabled")?.GetValue(btn) as bool?;
                                if (isEnabled ?? true)
                                {
                                    unlockedModes.Add(label);
                                    modeOptions.Add(new Dictionary<string, object?>
                                    {
                                        ["name"] = label,
                                        ["enabled"] = true
                                    });
                                }
                            }
                        }
                        catch { }
                    }
                    result["unlocked_game_modes"] = unlockedModes;
                    AddMenuOptionIfVisible(modeOptions, spSubmenu, "_backButton", "back");
                    result["options"] = modeOptions;
                }
                // 13. Multiplayer host submenu
                else if (FindFirst<NMultiplayerHostSubmenu>(tree.Root) is { } mpHostSubmenu && IsNodeVisible(mpHostSubmenu))
                {
                    result["menu_screen"] = "multiplayer_host";
                    result["message"] = "Multiplayer host: select game mode.";

                    var modeOptions = new List<Dictionary<string, object?>>();
                    var modeFields = new[] { ("_standardButton", "standard"), ("_dailyButton", "daily"), ("_customButton", "custom") };
                    foreach (var (fieldName, label) in modeFields)
                    {
                        try
                        {
                            var btn = GetInstanceFieldValue(mpHostSubmenu, fieldName);
                            if (btn is Control ctrl && IsNodeVisible(ctrl))
                            {
                                var isEnabled = btn.GetType().GetProperty("IsEnabled")?.GetValue(btn) as bool?;
                                modeOptions.Add(new Dictionary<string, object?>
                                {
                                    ["name"] = label,
                                    ["enabled"] = isEnabled ?? true
                                });
                            }
                        }
                        catch { }
                    }
                    AddMenuOptionIfVisible(modeOptions, mpHostSubmenu, "_backButton", "back");
                    result["options"] = modeOptions;
                }
                // 14. Multiplayer submenu
                else if (FindFirst<NMultiplayerSubmenu>(tree.Root) is { } mpSubmenu && IsNodeVisible(mpSubmenu))
                {
                    result["menu_screen"] = "multiplayer";
                    result["message"] = "Multiplayer menu.";

                    var mpOptions = new List<Dictionary<string, object?>>();
                    var mpFields = new[] { ("_hostButton", "host"), ("_joinButton", "join"), ("_loadButton", "load"), ("_abandonButton", "abandon") };
                    foreach (var (fieldName, label) in mpFields)
                    {
                        try
                        {
                            var btn = GetInstanceFieldValue(mpSubmenu, fieldName);
                            if (btn is Control ctrl && IsNodeVisible(ctrl))
                            {
                                var isEnabled = btn.GetType().GetProperty("IsEnabled")?.GetValue(btn) as bool?;
                                mpOptions.Add(new Dictionary<string, object?>
                                {
                                    ["name"] = label,
                                    ["enabled"] = isEnabled ?? true
                                });
                            }
                        }
                        catch { }
                    }
                    AddMenuOptionIfVisible(mpOptions, mpSubmenu, "_backButton", "back");
                    result["options"] = mpOptions;
                }
                // 15. Main menu fallback
                else
                {
                    result["menu_screen"] = "main";
                    result["message"] = "Main menu.";

                    var mainMenu = FindFirst<NMainMenu>(tree.Root);
                    if (mainMenu != null)
                    {
                        var options = new List<string>();
                        var blockedOptions = new List<Dictionary<string, object?>>();
                        var fields = new[] { "_continueButton", "_abandonRunButton", "_singleplayerButton", "_multiplayerButton", "_compendiumButton", "_timelineButton", "_settingsButton", "_quitButton" };
                        var labels = new[] { "continue", "abandon_run", "singleplayer", "multiplayer", "compendium", "timeline", "settings", "quit" };
                        var unrevealedEpochs = GetProgressEpochIdsByState("Obtained", "ObtainedNoSlot");
                        for (int i = 0; i < fields.Length; i++)
                        {
                            try
                            {
                                var btn = GetInstanceFieldValue(mainMenu, fields[i]);
                                if (btn is NClickableControl clickable &&
                                    clickable.IsEnabled &&
                                    clickable.Visible &&
                                    clickable.IsVisibleInTree())
                                {
                                    if (labels[i] == "timeline" && unrevealedEpochs.Count > 0)
                                    {
                                        blockedOptions.Add(new Dictionary<string, object?>
                                        {
                                            ["name"] = "timeline",
                                            ["enabled"] = false,
                                            ["reason"] = "manual_epoch_reveal_required",
                                            ["pending_epoch_ids"] = unrevealedEpochs
                                        });
                                        continue;
                                    }

                                    options.Add(labels[i]);
                                }
                            }
                            catch { }
                        }
                        if (options.Count > 0)
                            result["options"] = options;
                        if (blockedOptions.Count > 0)
                            result["blocked_options"] = blockedOptions;
                    }
                }
            }
            else
            {
                result["message"] = "No run in progress.";
            }

            return result;
        }

        var runState = RunManager.Instance.DebugOnlyGetState();
        if (runState == null)
        {
            if (tree?.Root != null)
            {
                var activeCharSelect = FindFirst<NCharacterSelectScreen>(tree.Root);
                if (activeCharSelect != null && IsNodeVisible(activeCharSelect))
                {
                    AddCharacterSelectMenuState(result, activeCharSelect);
                    return result;
                }
            }

            result["state_type"] = "unknown";
            return result;
        }

        // Overlays can appear on top of any room (events, rest sites, combat).
        // Rewards/card-reward overlays defer to the map - they may linger on the
        // overlay stack while the map opens after the player clicks proceed.
        var topOverlay = NOverlayStack.Instance?.Peek();
        var currentRoom = runState.CurrentRoom;
        bool mapIsOpen = IsMapScreenOpenOrVisible();
        if (topOverlay is NCardGridSelectionScreen cardSelectScreen)
        {
            result["state_type"] = "card_select";
            var csDict = BuildCardSelectState(cardSelectScreen, runState);
            if (currentRoom is CombatRoom activeCombatRoom && CombatManager.Instance.IsInProgress)
            {
                csDict["in_combat"] = true;
                result["battle"] = BuildBattleState(runState, activeCombatRoom);
            }
            result["card_select"] = csDict;
        }
        else if (topOverlay is NChooseACardSelectionScreen chooseCardScreen)
        {
            result["state_type"] = "card_select";
            var csDict = BuildChooseCardState(chooseCardScreen, runState);
            if (currentRoom is CombatRoom activeCombatRoom && CombatManager.Instance.IsInProgress)
            {
                csDict["in_combat"] = true;
                result["battle"] = BuildBattleState(runState, activeCombatRoom);
            }
            result["card_select"] = csDict;
        }
        else if (topOverlay is NChooseABundleSelectionScreen bundleScreen)
        {
            result["state_type"] = "bundle_select";
            result["bundle_select"] = BuildBundleSelectState(bundleScreen, runState);
        }
        else if (topOverlay is NChooseARelicSelection relicSelectScreen)
        {
            result["state_type"] = "relic_select";
            result["relic_select"] = BuildRelicSelectState(relicSelectScreen, runState);
        }
        else if (!mapIsOpen && topOverlay is NCrystalSphereScreen crystalSphereScreen)
        {
            // Mirror the NRewardsScreen guard below: the Crystal Sphere overlay
            // lingers on the stack after proceed is clicked (only ClearScreens
            // on the next room transition pops it). Once the map opens on top,
            // report "map" so state matches the screen the player can interact
            // with. See issue #73.
            result["state_type"] = "crystal_sphere";
            result["crystal_sphere"] = BuildCrystalSphereState(crystalSphereScreen, runState);
        }
        else if (!mapIsOpen && topOverlay is NCardRewardSelectionScreen cardRewardScreen)
        {
            result["state_type"] = "card_reward";
            result["card_reward"] = BuildCardRewardState(cardRewardScreen);
        }
        else if (!mapIsOpen && topOverlay is NRewardsScreen rewardsScreen)
        {
            result["state_type"] = "rewards";
            result["rewards"] = BuildRewardsState(rewardsScreen, runState);
        }
        else if (topOverlay is NGameOverScreen gameOverScreen)
        {
            PopulateGameOverState(result, gameOverScreen, runState);
        }
        else if (topOverlay is IOverlayScreen
                 && topOverlay is not NRewardsScreen
                 && topOverlay is not NCardRewardSelectionScreen
                 && topOverlay is not NCrystalSphereScreen)
        {
            // Catch-all for unhandled overlays - prevents soft-locks.
            // Overlays that linger on the stack while the map takes over
            // (rewards, card reward, Crystal Sphere) are excluded so the
            // fallback below reports "map" once mapIsOpen is true.
            result["state_type"] = "overlay";
            result["overlay"] = new Dictionary<string, object?>
            {
                ["screen_type"] = topOverlay.GetType().Name,
                ["message"] = $"An overlay ({topOverlay.GetType().Name}) is active. It may require manual interaction in-game."
            };
        }
        else if (mapIsOpen)
        {
            result["state_type"] = "map";
            result["map"] = BuildMapState(runState);
        }
        else if (currentRoom is CombatRoom combatRoom)
        {
            if (CombatManager.Instance.IsInProgress)
            {
                // Check for in-combat hand card selection (e.g., "Select a card to exhaust")
                var playerHand = NPlayerHand.Instance;
                if (playerHand != null && playerHand.IsInCardSelection)
                {
                    result["state_type"] = "hand_select";
                    result["hand_select"] = BuildHandSelectState(playerHand, runState);
                    result["battle"] = BuildBattleState(runState, combatRoom);
                }
                else
                {
                    result["state_type"] = combatRoom.RoomType.ToString().ToLower(); // monster, elite, boss
                    result["battle"] = BuildBattleState(runState, combatRoom);
                }
            }
            else
            {
                // After combat ends - reward/card/map overlays are caught by top-level checks above.
                result["state_type"] = combatRoom.RoomType.ToString().ToLower();
                result["message"] = "Combat ended. Waiting for rewards...";
            }
        }
        else if (currentRoom is EventRoom eventRoom)
        {
            if (eventRoom.CanonicalEvent is FakeMerchant)
            {
                result["state_type"] = "fake_merchant";
                result["fake_merchant"] = BuildFakeMerchantState(eventRoom, runState);
            }
            else
            {
                result["state_type"] = "event";
                result["event"] = BuildEventState(eventRoom, runState);
            }
        }
        else if (currentRoom is MapRoom)
        {
            result["state_type"] = "map";
            result["map"] = BuildMapState(runState);
        }
        else if (currentRoom is MerchantRoom merchantRoom)
        {
            result["state_type"] = "shop";
            result["shop"] = BuildShopState(merchantRoom, runState);
        }
        else if (currentRoom is RestSiteRoom restSiteRoom)
        {
            result["state_type"] = "rest_site";
            result["rest_site"] = BuildRestSiteState(restSiteRoom, runState);
        }
        else if (currentRoom is TreasureRoom treasureRoom)
        {
            result["state_type"] = "treasure";
            result["treasure"] = BuildTreasureState(treasureRoom, runState);
        }
        else if (currentRoom == null && tree?.Root != null)
        {
            var activeCharSelect = FindFirst<NCharacterSelectScreen>(tree.Root);
            if (activeCharSelect != null && IsNodeVisible(activeCharSelect))
            {
                AddCharacterSelectMenuState(result, activeCharSelect);
            }
            else
            {
                result["state_type"] = "unknown";
                result["room_type"] = null;
            }
        }
        else
        {
            result["state_type"] = "unknown";
            result["room_type"] = currentRoom?.GetType().Name;
        }

        // Common run info
        var runInfo = new Dictionary<string, object?>
        {
            ["act"] = runState.CurrentActIndex + 1,
            ["act_id"] = runState.Act?.Id?.Entry,
            ["floor"] = runState.TotalFloor,
            ["game_mode"] = runState.IsCustomGame ? "custom" : runState.GameMode.ToString().ToLowerInvariant(),
            ["ascension"] = runState.AscensionLevel,
            ["seed"] = runState.Rng?.StringSeed ?? runState.Rng?.Seed.ToString(),
            ["build_id"] = GetGameBuildId()
        };
        var actEncounterModel = BuildActEncounterModel(runState);
        if (actEncounterModel != null)
            runInfo["act_encounter_model"] = actEncounterModel;
        result["run"] = runInfo;

        // Always include full player data (relics, potions, deck, etc.) on every screen
        var _player = LocalContext.GetMe(runState);
        if (_player != null)
        {
            result["player"] = BuildPlayerState(_player);
        }

        return result;
    }

    internal static void PopulateGameOverState(Dictionary<string, object?> result, NGameOverScreen gameOverScreen, RunState? runState)
    {
        bool continueReady = GetInstanceFieldValue(gameOverScreen, "_continueButton") is NClickableControl goContinueBtn
            && IsNodeVisible(goContinueBtn)
            && goContinueBtn.IsEnabled;
        bool leaderboardReady = GetInstanceFieldValue(gameOverScreen, "_leaderboardButton") is NClickableControl goLeaderboardBtn
            && IsNodeVisible(goLeaderboardBtn)
            && goLeaderboardBtn.IsEnabled;
        bool mainMenuReady = GetInstanceFieldValue(gameOverScreen, "_mainMenuButton") is NClickableControl goMainMenuBtn
            && IsNodeVisible(goMainMenuBtn)
            && goMainMenuBtn.IsEnabled;
        bool isAnimatingSummary = GetInstanceFieldValue(gameOverScreen, "_isAnimatingSummary") is true;
        bool discoveredEpochs = false;
        try
        {
            var discMethod = typeof(NGameOverScreen).GetMethod(
                "DiscoveredAnyEpochs",
                System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.Public | System.Reflection.BindingFlags.NonPublic);
            if (discMethod?.Invoke(gameOverScreen, null) is bool discVal)
                discoveredEpochs = discVal;
        }
        catch { }
        var actionableOptions = new List<string>();
        if (continueReady)
            actionableOptions.Add("continue");
        if (leaderboardReady)
            actionableOptions.Add("leaderboard");
        if (mainMenuReady)
            actionableOptions.Add("main_menu");
        var options = new List<string>(actionableOptions);
        if (!options.Contains("main_menu"))
            options.Add("main_menu");
        string stage = mainMenuReady
            ? "main_menu_ready"
            : leaderboardReady
                ? "leaderboard_ready"
                : continueReady
                    ? "continue_ready"
                    : isAnimatingSummary
                        ? "animating_summary"
                        : "intro";
        var goDict = new Dictionary<string, object?>
        {
            ["message"] = "Run ended.",
            ["options"] = options,
            ["actionable_options"] = actionableOptions,
            ["stage"] = stage,
            ["is_animating_summary"] = isAnimatingSummary,
            ["discovered_epochs"] = discoveredEpochs
        };
        var history = RunManager.Instance?.History;
        if (history == null)
        {
            var histField = typeof(NGameOverScreen).GetField(
                "_history",
                System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.NonPublic);
            history = histField?.GetValue(gameOverScreen) as RunHistory;
        }
        if (history != null)
        {
            goDict["is_victory"] = history.Win;
            goDict["was_abandoned"] = history.WasAbandoned;
            string? killedBy = null;
            if (history.KilledByEncounter != null
                && !string.IsNullOrEmpty(history.KilledByEncounter.Entry)
                && history.KilledByEncounter.Entry != "NONE")
            {
                killedBy = history.KilledByEncounter.Entry;
            }
            else if (history.KilledByEvent != null
                     && !string.IsNullOrEmpty(history.KilledByEvent.Entry)
                     && history.KilledByEvent.Entry != "NONE")
            {
                killedBy = history.KilledByEvent.Entry;
            }
            if (killedBy != null)
                goDict["killed_by"] = killedBy;
        }
        if (!goDict.ContainsKey("is_victory"))
        {
            var resultField = typeof(NGameOverScreen).GetField(
                "_result",
                System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.NonPublic);
            if (resultField?.GetValue(gameOverScreen) is PostRunProgressUpdateResult updateResult)
            {
                var serializableRun = updateResult.run;
                if (serializableRun != null)
                {
                    if (serializableRun.WinTime > 0)
                        goDict["is_victory"] = true;
                    else if (serializableRun.EventsSeen != null
                             && serializableRun.EventsSeen.Any(ev => string.Equals(ev.Entry, "THE_ARCHITECT", StringComparison.OrdinalIgnoreCase)))
                        goDict["is_victory"] = true;
                }
            }
        }
        if (!goDict.ContainsKey("is_victory"))
        {
            var rm = RunManager.Instance;
            if (rm != null)
            {
                if (rm.IsAbandoned)
                {
                    goDict["was_abandoned"] = true;
                    goDict["is_victory"] = false;
                }
                else if (rm.WinTime > 0)
                {
                    goDict["is_victory"] = true;
                }
            }
        }
        if (!goDict.ContainsKey("is_victory"))
        {
            var runStateField = typeof(NGameOverScreen).GetField(
                "_runState",
                System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.NonPublic);
            var goRunState = runStateField?.GetValue(gameOverScreen) as RunState ?? runState;
            if (goRunState != null)
            {
                bool sawArchitect = goRunState.VisitedEventIds != null
                    && goRunState.VisitedEventIds.Any(ev => string.Equals(ev.Entry, "THE_ARCHITECT", StringComparison.OrdinalIgnoreCase));
                bool wasAbandoned = goDict.TryGetValue("was_abandoned", out var abObj) && abObj is true;
                if (sawArchitect && !wasAbandoned)
                {
                    goDict["is_victory"] = true;
                }
                else
                {
                    var localPlayerField = typeof(NGameOverScreen).GetField(
                        "_localPlayer",
                        System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.NonPublic);
                    var localPlayer = localPlayerField?.GetValue(gameOverScreen) as Player
                        ?? LocalContext.GetMe(goRunState)
                        ?? goRunState.Players.FirstOrDefault();
                    if (localPlayer?.Creature != null && localPlayer.Creature.IsAlive && !wasAbandoned)
                        goDict["is_victory"] = true;
                }
            }
        }
        result["state_type"] = "game_over";
        result["game_over"] = goDict;
    }

    private static void PopulateLobbyCharacterOptions(
        Dictionary<string, object?> result,
        Node screen,
        List<Dictionary<string, object?>> options,
        NCharacterSelectButton? skipSpecialBtn = null)
    {
        var buttons = FindAll<NCharacterSelectButton>(screen);
        var characters = new List<Dictionary<string, object?>>();
        foreach (var btn in buttons)
        {
            try
            {
                if (btn.IsRandom || (skipSpecialBtn != null && ReferenceEquals(btn, skipSpecialBtn)))
                    continue;
                if (btn.Character is { } cm && IsNodeVisible(btn))
                {
                    var characterId = cm.Id.Entry;
                    var characterName = SafeGetText(() => cm.Title);
                    options.Add(new Dictionary<string, object?>
                    {
                        ["name"] = characterId,
                        ["enabled"] = !btn.IsLocked
                    });

                    var charData = new Dictionary<string, object?>
                    {
                        ["name"] = characterName,
                        ["id"] = characterId,
                        ["locked"] = btn.IsLocked,
                        ["hp"] = cm.StartingHp,
                        ["gold"] = cm.StartingGold,
                        ["energy"] = cm.MaxEnergy,
                        ["description"] = SafeGetText(() => cm.CardsModifierDescription),
                    };

                    var startRelics = new List<Dictionary<string, object?>>();
                    foreach (var relic in cm.StartingRelics)
                    {
                        startRelics.Add(new Dictionary<string, object?>
                        {
                            ["name"] = SafeGetText(() => relic.Title),
                            ["description"] = SafeGetText(() => relic.DynamicDescription)
                        });
                    }
                    if (startRelics.Count > 0)
                        charData["starting_relics"] = startRelics;

                    var deckCards = new List<string>();
                    foreach (var card in cm.StartingDeck)
                        deckCards.Add(SafeGetText(() => card.Title) ?? "?");
                    if (deckCards.Count > 0)
                        charData["starting_deck"] = deckCards;

                    try
                    {
                        var allCards = cm.CardPool?.AllCards;
                        if (allCards != null)
                            charData["total_cards"] = System.Linq.Enumerable.Count(allCards);
                    }
                    catch { }

                    try
                    {
                        var allRelics = cm.RelicPool?.AllRelics;
                        if (allRelics != null)
                            charData["total_relics"] = System.Linq.Enumerable.Count(allRelics);
                    }
                    catch { }

                    try
                    {
                        var allPotions = cm.PotionPool?.AllPotions;
                        if (allPotions != null)
                            charData["total_potions"] = System.Linq.Enumerable.Count(allPotions);
                    }
                    catch { }

                    characters.Add(charData);
                }
            }
            catch { }
        }
        if (characters.Count > 0)
            result["characters"] = characters;
    }

    private static void AddBlitzMenuState(
        Dictionary<string, object?> result,
        NBlitzScreen blitzScreen)
    {
        result["state_type"] = "menu";
        result["menu_screen"] = "blitz";
        result["message"] = "Blitz character select.";
        var options = new List<Dictionary<string, object?>>();
        var randomBtn = GetInstanceFieldValue(blitzScreen, "_randomCharacterButton") as NCharacterSelectButton;
        PopulateLobbyCharacterOptions(result, blitzScreen, options, randomBtn);

        bool randomCharUnlocked = false;
        if (randomBtn != null && IsNodeVisible(randomBtn) && !randomBtn.IsLocked)
        {
            randomCharUnlocked = true;
            options.Add(new Dictionary<string, object?> { ["name"] = "RANDOM_CHARACTER", ["enabled"] = true });
        }
        result["random_character_unlocked"] = randomCharUnlocked;
        try
        {
            var lobby = blitzScreen.Lobby;
            if (lobby != null)
            {
                result["ascension"] = lobby.Ascension;
                result["max_ascension"] = lobby.MaxAscension;
                result["game_mode"] = "blitz";
            }
            else
            {
                var ascPanel = GetInstanceFieldValue(blitzScreen, "_ascensionPanel") as NAscensionPanel;
                if (ascPanel != null)
                    result["ascension"] = ascPanel.Ascension;
            }
        }
        catch { }
        AddMenuOptionIfVisible(options, blitzScreen, "_embarkButton", "confirm");
        AddMenuOptionIfVisible(options, blitzScreen, "_embarkButton", "embark");
        AddMenuOptionIfVisible(options, blitzScreen, "_backButton", "back");
        if (options.Count > 0)
            result["options"] = options;
    }

    private static void AddDreadMenuState(
        Dictionary<string, object?> result,
        NDreadScreen dreadScreen)
    {
        result["state_type"] = "menu";
        result["menu_screen"] = "dread";
        result["message"] = "Dread character select.";
        var options = new List<Dictionary<string, object?>>();
        var rotatingBtn = GetInstanceFieldValue(dreadScreen, "_rotatingCharacterButton") as NCharacterSelectButton;
        PopulateLobbyCharacterOptions(result, dreadScreen, options, rotatingBtn);

        bool rotatingUnlocked = rotatingBtn != null && IsNodeVisible(rotatingBtn) && !rotatingBtn.IsLocked;
        result["random_character_unlocked"] = rotatingUnlocked;
        if (rotatingUnlocked)
            options.Add(new Dictionary<string, object?> { ["name"] = "RANDOM_CHARACTER", ["enabled"] = true });
        result["game_mode"] = "dread";
        AddMenuOptionIfVisible(options, dreadScreen, "_embarkButton", "confirm");
        AddMenuOptionIfVisible(options, dreadScreen, "_embarkButton", "embark");
        AddMenuOptionIfVisible(options, dreadScreen, "_backButton", "back");
        if (options.Count > 0)
            result["options"] = options;
    }

    private static void AddCharacterSelectMenuState(
        Dictionary<string, object?> result,
        NCharacterSelectScreen charSelect)
    {
        result["state_type"] = "menu";
        result["menu_screen"] = "character_select";
        result["message"] = "Select a character.";

        var options = new List<Dictionary<string, object?>>();
        var randomBtn = GetInstanceFieldValue(charSelect, "_randomCharacterButton") as NCharacterSelectButton;
        PopulateLobbyCharacterOptions(result, charSelect, options, randomBtn);
        bool randomCharUnlocked = false;
        try
        {
            if (randomBtn != null && IsNodeVisible(randomBtn) && !randomBtn.IsLocked)
            {
                randomCharUnlocked = true;
                options.Add(new Dictionary<string, object?>
                {
                    ["name"] = "RANDOM_CHARACTER",
                    ["enabled"] = true
                });
            }
        }
        catch { }
        result["random_character_unlocked"] = randomCharUnlocked;

        try
        {
            var spLobby = charSelect.Lobby;
            if (spLobby != null)
            {
                result["ascension"] = spLobby.Ascension;
                result["max_ascension"] = spLobby.MaxAscension;
                result["game_mode"] = spLobby.GameMode.ToString().ToLowerInvariant();
            }
            else
            {
                var ascPanel = GetInstanceFieldValue(charSelect, "_ascensionPanel") as NAscensionPanel;
                if (ascPanel != null)
                    result["ascension"] = ascPanel.Ascension;
            }
        }
        catch { }
        var embarkBtn = GetInstanceFieldValue(charSelect, "_embarkButton");
        if (embarkBtn is NClickableControl embarkClickable && IsNodeVisible(embarkClickable))
        {
            options.Add(new Dictionary<string, object?>
            {
                ["name"] = "confirm",
                ["enabled"] = embarkClickable.IsEnabled
            });
            options.Add(new Dictionary<string, object?>
            {
                ["name"] = "embark",
                ["enabled"] = embarkClickable.IsEnabled
            });
        }

        // _backButton and _unreadyButton are surfaced as distinct options so MP callers
        // can distinguish "leave the lobby" from "retract my ready vote". In SP, only
        // _backButton ever becomes enabled. See NCharacterSelectScreen.OnEmbarkPressed /
        // OnUnreadyPressed for the toggle logic.
        var backBtn = GetInstanceFieldValue(charSelect, "_backButton");
        if (backBtn is NClickableControl backClickable && IsNodeVisible(backClickable))
        {
            options.Add(new Dictionary<string, object?>
            {
                ["name"] = "back",
                ["enabled"] = backClickable.IsEnabled
            });
        }

        // MP lobby block — surfaces roster / ready state / ascension when this character
        // select is part of a host or client lobby. SP runs leave the field absent.
        bool isMpCharSelect = false;
        try
        {
            var lobby = charSelect.Lobby;
            if (lobby != null && lobby.NetService != null && lobby.NetService.Type.IsMultiplayer())
            {
                isMpCharSelect = true;
                result["lobby"] = BuildStartRunLobbyState(lobby);
            }
        }
        catch { }

        // _unreadyButton is part of the scene in SP too but never becomes enabled there.
        // Only surface it as an option in MP, where it has a real role.
        if (isMpCharSelect)
        {
            var unreadyBtn = GetInstanceFieldValue(charSelect, "_unreadyButton");
            if (unreadyBtn is NClickableControl unreadyClickable && IsNodeVisible(unreadyClickable))
            {
                options.Add(new Dictionary<string, object?>
                {
                    ["name"] = "unready",
                    ["enabled"] = unreadyClickable.IsEnabled
                });
            }
        }

        if (options.Count > 0)
            result["options"] = options;
    }

    // v0.111: StartRunLobby no longer exposes a public MaxPlayers; read the private
    // backing field (set from the ctor's maxPlayers arg). Falls back to current count.
    private static int GetStartRunLobbyMaxPlayers(StartRunLobby lobby)
    {
        try
        {
            var f = typeof(StartRunLobby).GetField("_maxPlayers",
                System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.NonPublic);
            if (f != null && f.GetValue(lobby) is int n)
                return n;
        }
        catch { }
        return lobby.Players.Count;
    }

    private static Dictionary<string, object?> BuildStartRunLobbyState(StartRunLobby lobby)
    {
        var lobbyState = new Dictionary<string, object?>
        {
            ["type"] = lobby.NetService.Type switch
            {
                NetGameType.Host => "host",
                NetGameType.Client => "client",
                NetGameType.Singleplayer => "singleplayer",
                _ => lobby.NetService.Type.ToString().ToLowerInvariant()
            },
            ["game_mode"] = lobby.GameMode.ToString().ToLowerInvariant(),
            ["max_players"] = GetStartRunLobbyMaxPlayers(lobby),
            ["ascension"] = lobby.Ascension,
            ["max_ascension"] = lobby.MaxAscension,
            ["all_ready"] = lobby.Players.Count > 0 && lobby.Players.All(p => p.isReady),
            ["is_about_to_begin"] = SafeIsAboutToBeginGame(lobby)
        };

        // is_local_ready === local player has hit Embark in MP and is now waiting.
        // Mirrors NCharacterSelectScreen._readyAndWaitingContainer.Visible.
        try
        {
            var local = lobby.LocalPlayer;
            lobbyState["is_local_ready"] = local.isReady;
            lobbyState["local_player_id"] = local.id.ToString();
        }
        catch { }

        var players = new List<Dictionary<string, object?>>();
        ulong localId;
        try { localId = lobby.LocalPlayer.id; } catch { localId = 0; }
        ulong hostId = lobby.NetService.Type == NetGameType.Host ? localId : 0;

        foreach (var p in lobby.Players)
        {
            var entry = new Dictionary<string, object?>
            {
                ["id"] = p.id.ToString(),
                ["slot_id"] = p.slotId,
                ["is_local"] = p.id == localId,
                // We can only positively identify the host as "us" when we ARE the host;
                // a client doesn't know which remote id is the host without inspecting
                // the net service. Keep it simple and only flag is_host=true for self
                // when hosting — clients can infer host-ness by player_id when needed.
                ["is_host"] = p.id == hostId && hostId != 0,
                ["character"] = SafeGetText(() => p.character?.Title)
                                ?? p.character?.Id.Entry,
                ["character_id"] = p.character?.Id.Entry,
                ["is_ready"] = p.isReady,
                ["platform_name"] = SafeGetPlayerName(lobby.NetService.Platform, p.id)
            };
            players.Add(entry);
        }
        lobbyState["players"] = players;
        lobbyState["player_count"] = players.Count;

        if (!string.IsNullOrEmpty(lobby.Seed))
            lobbyState["seed"] = lobby.Seed;

        return lobbyState;
    }

    private static bool SafeIsAboutToBeginGame(StartRunLobby lobby)
    {
        try { return lobby.IsAboutToBeginGame(); }
        catch { return false; }
    }

    private static string? SafeGetPlayerName(PlatformType platform, ulong playerId)
    {
        try { return PlatformUtil.GetPlayerName(platform, playerId); }
        catch { return null; }
    }

    private static void AddMultiplayerJoinMenuState(
        Dictionary<string, object?> result,
        NJoinFriendScreen joinScreen)
    {
        result["state_type"] = "menu";
        result["menu_screen"] = "multiplayer_join";

        // FastMP: when Steam isn't initialized OR --fastmp is set, OnSubmenuOpened auto-
        // joins localhost:33771 instead of presenting friends. This is a debug/local-dev
        // path. We surface it so callers don't try to hit "refresh" expecting a list.
        bool fastMp = !SteamInitializer.Initialized || CommandLineHelper.HasArg("fastmp");
        result["fast_mp"] = fastMp;

        var loadingFriends = GetInstanceFieldValue(joinScreen, "_loadingFriendsIndicator") as Control;
        var loadingOverlay = GetInstanceFieldValue(joinScreen, "_loadingOverlay") as Control;
        bool loading = (loadingFriends != null && loadingFriends.Visible)
                       || (loadingOverlay != null && loadingOverlay.Visible);
        result["loading"] = loading;

        var noFriendsLabel = GetInstanceFieldValue(joinScreen, "_noFriendsLabel") as Control;
        bool noFriends = noFriendsLabel != null && noFriendsLabel.Visible;
        result["no_friends"] = noFriends;

        var friends = new List<Dictionary<string, object?>>();
        var options = new List<Dictionary<string, object?>>();

        var buttonContainer = GetInstanceFieldValue(joinScreen, "_buttonContainer") as Control;
        if (buttonContainer != null)
        {
            int index = 0;
            foreach (var child in buttonContainer.GetChildren())
            {
                if (child is NJoinFriendButton friendBtn)
                {
                    string? name = null;
                    try { name = PlatformUtil.GetPlayerName(PlatformUtil.PrimaryPlatform, friendBtn.PlayerId); }
                    catch { }

                    friends.Add(new Dictionary<string, object?>
                    {
                        ["index"] = index,
                        ["name"] = name,
                        ["player_id"] = friendBtn.PlayerId.ToString(),
                        ["enabled"] = friendBtn.IsEnabled
                    });
                    options.Add(new Dictionary<string, object?>
                    {
                        ["name"] = $"join_{index}",
                        ["enabled"] = friendBtn.IsEnabled
                    });
                    index++;
                }
            }
        }
        result["friends"] = friends;

        var refreshBtn = GetInstanceFieldValue(joinScreen, "_refreshButton") as NClickableControl;
        if (refreshBtn != null && IsNodeVisible(refreshBtn))
        {
            options.Add(new Dictionary<string, object?>
            {
                ["name"] = "refresh",
                ["enabled"] = refreshBtn.IsEnabled && !loading
            });
        }
        AddMenuOptionIfVisible(options, joinScreen, "_backButton", "back");

        if (fastMp)
        {
            result["message"] = loading
                ? "FastMP join flow is connecting to localhost:33771..."
                : "FastMP mode (no Steam): join screen auto-connects to localhost:33771.";
        }
        else if (loading)
        {
            result["message"] = "Refreshing friend list...";
        }
        else if (noFriends)
        {
            result["message"] = "No friends with open lobbies. Use 'refresh' to retry, or 'back' to return.";
        }
        else
        {
            result["message"] = "Pick a friend to join, or 'refresh' to update the list.";
        }

        result["options"] = options;
    }

    private static void AddMultiplayerLoadLobbyMenuState(
        Dictionary<string, object?> result,
        NMultiplayerLoadGameScreen loadLobby)
    {
        result["state_type"] = "menu";
        result["menu_screen"] = "multiplayer_load_lobby";

        var lobby = GetInstanceFieldValue(loadLobby, "_runLobby") as LoadRunLobby;
        if (lobby != null)
        {
            var info = new Dictionary<string, object?>
            {
                ["type"] = lobby.NetService.Type switch
                {
                    NetGameType.Host => "host",
                    NetGameType.Client => "client",
                    _ => lobby.NetService.Type.ToString().ToLowerInvariant()
                },
                ["game_mode"] = lobby.GameMode.ToString().ToLowerInvariant(),
                ["ascension"] = lobby.Run?.Ascension ?? 0,
                ["act"] = (lobby.Run?.CurrentActIndex ?? 0) + 1,
                ["floor"] = lobby.Run?.VisitedMapCoords?.Count ?? 0
            };

            try
            {
                var localPlayer = lobby.Run?.Players?.FirstOrDefault(p => p.NetId == lobby.NetService.NetId);
                if (localPlayer != null)
                {
                    info["character_id"] = localPlayer.CharacterId?.Entry;
                    info["current_hp"] = localPlayer.CurrentHp;
                    info["max_hp"] = localPlayer.MaxHp;
                    info["gold"] = localPlayer.Gold;
                }
            }
            catch { }

            info["expected_player_count"] = lobby.Run?.Players?.Count ?? 0;
            // v0.111: connected players are the lobby's Players (PlayerCount/PlayerIds);
            // the old ConnectedPlayerIds property was removed.
            info["connected_player_count"] = lobby.PlayerCount;

            // v0.111 restores LoadRunLobby.IsAboutToBeginGame(); use it directly.
            bool aboutToBegin = false;
            try { aboutToBegin = lobby.IsAboutToBeginGame(); }
            catch { }
            info["all_ready"] = aboutToBegin;
            info["is_about_to_begin"] = aboutToBegin;

            // Per-player ready/connected breakdown
            var players = new List<Dictionary<string, object?>>();
            try
            {
                if (lobby.Run?.Players != null)
                {
                    foreach (var sp in lobby.Run.Players)
                    {
                        bool isConnected = lobby.PlayerIds.Contains(sp.NetId);
                        bool isReady = false;
                        try { isReady = lobby.IsPlayerReady(sp.NetId); } catch { }
                        players.Add(new Dictionary<string, object?>
                        {
                            ["id"] = sp.NetId.ToString(),
                            ["is_local"] = sp.NetId == lobby.NetService.NetId,
                            ["character_id"] = sp.CharacterId?.Entry,
                            ["is_connected"] = isConnected,
                            ["is_ready"] = isReady,
                            ["platform_name"] = SafeGetPlayerName(lobby.NetService.Platform, sp.NetId)
                        });
                    }
                }
            }
            catch { }
            info["players"] = players;

            result["lobby"] = info;
        }

        var options = new List<Dictionary<string, object?>>();

        var confirmBtn = GetInstanceFieldValue(loadLobby, "_confirmButton") as NClickableControl;
        if (confirmBtn != null && IsNodeVisible(confirmBtn))
        {
            options.Add(new Dictionary<string, object?>
            {
                ["name"] = "confirm",
                ["enabled"] = confirmBtn.IsEnabled
            });
            options.Add(new Dictionary<string, object?>
            {
                ["name"] = "embark",
                ["enabled"] = confirmBtn.IsEnabled
            });
        }

        var backBtn2 = GetInstanceFieldValue(loadLobby, "_backButton") as NClickableControl;
        if (backBtn2 != null && IsNodeVisible(backBtn2))
        {
            options.Add(new Dictionary<string, object?>
            {
                ["name"] = "back",
                ["enabled"] = backBtn2.IsEnabled
            });
        }

        var unreadyBtn2 = GetInstanceFieldValue(loadLobby, "_unreadyButton") as NClickableControl;
        if (unreadyBtn2 != null && IsNodeVisible(unreadyBtn2))
        {
            options.Add(new Dictionary<string, object?>
            {
                ["name"] = "unready",
                ["enabled"] = unreadyBtn2.IsEnabled
            });
        }

        result["options"] = options;
        result["message"] = "Multiplayer load lobby. Confirm to ready up; once everyone is connected and ready, the run resumes.";
    }

    private static Dictionary<string, object?> BuildBattleState(RunState runState, CombatRoom combatRoom)
    {
        var combatState = CombatManager.Instance.DebugOnlyGetState();
        var battle = new Dictionary<string, object?>();

        if (combatState == null)
        {
            battle["error"] = "Combat state unavailable";
            return battle;
        }

        battle["round"] = combatState.RoundNumber;
        battle["turn"] = combatState.CurrentSide.ToString().ToLower();
        battle["is_play_phase"] = IsPlayPhase(combatState);
        if (combatRoom.Encounter?.Id?.Entry is string encId && !string.IsNullOrEmpty(encId))
            battle["encounter_id"] = encId;
        var uiHand = NCombatRoom.Instance?.Ui?.Hand;
        bool inCardPlay = (uiHand != null && uiHand.InCardPlay)
                          || (RunManager.Instance?.ActionExecutor?.IsRunning == true);
        battle["in_card_play"] = inCardPlay;

        // Enemies
        var enemies = new List<Dictionary<string, object?>>();
        var revivingEnemies = new List<Dictionary<string, object?>>();
        var entityCounts = new Dictionary<string, int>();
        EnsureStableEntityMap(combatState);
        foreach (var creature in combatState.Enemies)
        {
            if (creature.IsAlive)
            {
                enemies.Add(BuildEnemyState(creature, entityCounts, combatState, enemies.Count));
                continue;
            }
            GetStableEnemyEntityId(combatState, creature, entityCounts);
            bool isReviving = creature.Powers.Any(IsPowerReviving);
            if (isReviving)
            {
                var monster = creature.Monster;
                string baseId = monster?.Id.Entry ?? "unknown";
                revivingEnemies.Add(new Dictionary<string, object?>
                {
                    ["id"] = baseId,
                    ["name"] = SafeGetText(() => monster?.Title) ?? creature.Name,
                    ["is_reviving"] = true,
                    ["powers"] = creature.Powers.Select(p => p.Id.Entry).ToList()
                });
            }
        }
        battle["enemies"] = enemies;
        if (revivingEnemies.Count > 0)
        {
            battle["has_pending_revive"] = true;
            battle["reviving_enemies"] = revivingEnemies;
        }
        return battle;
    }

    private static bool IsPowerReviving(PowerModel power)
    {
        var prop = power.GetType().GetProperty(
            "IsReviving",
            System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.Public | System.Reflection.BindingFlags.NonPublic);
        return prop?.GetValue(power) is true;
    }

    private static Dictionary<string, object?> BuildPlayerState(Player player)
    {
        var state = new Dictionary<string, object?>();
        var creature = player.Creature;
        var combatState = player.PlayerCombatState;

        state["character"] = SafeGetText(() => player.Character.Title);
        state["character_id"] = player.Character?.Id.Entry;
        state["hp"] = creature.CurrentHp;
        state["max_hp"] = creature.MaxHp;
        state["block"] = creature.Block;

        // PlayerCombatState can linger after combat while on map/rest/shop. Energy/MaxEnergy getters
        // run hooks (e.g. Hook.ModifyMaxEnergy) that null-ref without a live combat - only serialize
        // combat fields when a fight is actually in progress.
        if (combatState != null && CombatManager.Instance.IsInProgress)
        {
            state["energy"] = combatState.Energy;
            state["max_energy"] = combatState.MaxEnergy;

            // Stars (The Regent's resource, conditionally shown)
            if (player.Character?.ShouldAlwaysShowStarCounter == true || combatState.Stars > 0)
            {
                state["stars"] = combatState.Stars;
            }

            // Arrows (The Fool's resource)
            var arrows = combatState.Arrows;
            bool isFool = string.Equals(player.Character?.Id.Entry, "FOOL", StringComparison.OrdinalIgnoreCase);
            if (isFool || (arrows != null && arrows.Count > 0))
            {
                state["arrows"] = combatState.AvailableArrowCount;
                state["total_arrows"] = arrows?.Count ?? 0;
            }

            // Melodies played this turn (The Fool's resource)
            try
            {
                var melodiesPlayed = new List<string>();
                // The game replaced Played*ThisTurn/MelodiesThisTurn with Has*Melody/MelodyCount
                // (melodies currently held). Keep the legacy JSON field names.
                if (MelodyCmd.HasWahMelody(player)) melodiesPlayed.Add("WAH");
                if (MelodyCmd.HasChoMelody(player)) melodiesPlayed.Add("CHO");
                if (MelodyCmd.HasKiMelody(player)) melodiesPlayed.Add("KI");
                int melodiesThisTurn = MelodyCmd.MelodyCount(player);
                if (melodiesThisTurn > 0 || melodiesPlayed.Count > 0 || isFool)
                {
                    state["melodies_this_turn"] = melodiesThisTurn;
                    state["melodies_played_this_turn"] = melodiesPlayed;
                }
            }
            catch { /* non-fatal during state transitions */ }

            // Facing direction when Surrounded (e.g., Kaiser Crab boss)
            var surrounded = creature.Powers.OfType<SurroundedPower>().FirstOrDefault();
            if (surrounded != null)
            {
                state["facing"] = surrounded.Facing.ToString().ToLowerInvariant();
            }

            // Per-turn exact telemetry from CombatHistory (survives mid-turn hand_select/card_select interrupts)
            try
            {
                var combatHistory = CombatManager.Instance.History;
                var liveCombatState = CombatManager.Instance.DebugOnlyGetState();
                if (combatHistory != null && liveCombatState != null)
                {
                    int attacksPlayedThisTurn = 0;
                    int cardsPlayedThisTurn = 0;
                    foreach (var entry in combatHistory.CardPlaysStarted)
                    {
                        if (entry.HappenedThisTurn(liveCombatState)
                            && entry.CardPlay?.Card?.Owner == player)
                        {
                            cardsPlayedThisTurn++;
                            if (entry.CardPlay.Card.Type == CardType.Attack)
                            {
                                attacksPlayedThisTurn++;
                            }
                        }
                    }
                    state["attacks_played_this_turn"] = attacksPlayedThisTurn;
                    state["cards_played_this_turn"] = cardsPlayedThisTurn;

                    int exhaustedThisTurn = 0;
                    foreach (var entry in combatHistory.Entries)
                    {
                        if (entry.HappenedThisTurn(liveCombatState)
                            && entry is MegaCrit.Sts2.Core.Combat.History.Entries.CardExhaustedEntry exhEntry
                            && exhEntry.Card?.Owner == player)
                        {
                            exhaustedThisTurn++;
                        }
                    }
                    state["exhausted_this_turn"] = exhaustedThisTurn;
                }
            }
            catch { /* non-fatal during state transitions */ }

            // Hand
            var aliveEnemies = CombatManager.Instance.DebugOnlyGetState()?.Enemies.Where(e => e.IsAlive).ToList();
            var hand = new List<Dictionary<string, object?>>();
            int cardIndex = 0;
            foreach (var card in combatState.Hand.Cards)
            {
                hand.Add(BuildCardState(card, cardIndex, aliveEnemies));
                cardIndex++;
            }
            state["hand"] = hand;

            // Pile counts
            state["draw_pile_count"] = combatState.DrawPile.Cards.Count;
            state["discard_pile_count"] = combatState.DiscardPile.Cards.Count;
            state["exhaust_pile_count"] = combatState.ExhaustPile.Cards.Count;

            // Pile contents (draw pile sorted by rarity then card ID, matching in-game display)
            var drawCards = combatState.DrawPile.Cards.ToList();
            drawCards.Sort((c1, c2) => c1.Rarity != c2.Rarity
                ? c1.Rarity.CompareTo(c2.Rarity)
                : string.Compare(c1.Id.Entry, c2.Id.Entry, StringComparison.Ordinal));
            state["draw_pile"] = BuildPileCardList(drawCards, PileType.Draw);
            state["discard_pile"] = BuildPileCardList(combatState.DiscardPile.Cards, PileType.Discard);
            state["exhaust_pile"] = BuildPileCardList(combatState.ExhaustPile.Cards, PileType.Exhaust);

            // Orbs
            var orbQueue = combatState.OrbQueue;
            if (orbQueue != null && orbQueue.Capacity > 0)
            {
                var orbs = new List<Dictionary<string, object?>>();
                foreach (var orb in orbQueue.Orbs)
                {
                    // Populate SmartDescription placeholders with Focus-modified values,
                    // mirroring OrbModel.HoverTips getter (OrbModel.cs:92-94)
                    string? description = SafeGetText(() =>
                    {
                        var desc = orb.SmartDescription;
                        desc.Add("energyPrefix", orb.Owner.Character.CardPool.Title);
                        desc.Add("Passive", orb.PassiveVal);
                        desc.Add("Evoke", orb.EvokeVal);
                        return desc;
                    });
                    orbs.Add(new Dictionary<string, object?>
                    {
                        ["id"] = orb.Id.Entry,
                        ["name"] = SafeGetText(() => orb.Title),
                        ["description"] = description,
                        ["passive_val"] = orb.PassiveVal,
                        ["evoke_val"] = orb.EvokeVal,
                        ["keywords"] = BuildHoverTips(orb.HoverTips)
                    });
                }
                state["orbs"] = orbs;
                state["orb_slots"] = orbQueue.Capacity;
                state["orb_empty_slots"] = orbQueue.Capacity - orbQueue.Orbs.Count;
            }

            // Pets (Osty for Necrobinder)
            var pets = BuildPetsState(player);
            if (pets.Count > 0)
            {
                state["pets"] = pets;
            }
        }

        state["gold"] = player.Gold;

        // Powers (status effects)
        state["status"] = BuildPowersState(creature);

        // Relics
        var relics = new List<Dictionary<string, object?>>();
        foreach (var relic in player.Relics)
        {
            var relicEntry = new Dictionary<string, object?>
            {
                ["id"] = relic.Id.Entry,
                ["name"] = SafeGetText(() => relic.Title),
                ["description"] = SafeGetText(() => relic.DynamicDescription),
                ["counter"] = relic.ShowCounter ? relic.DisplayAmount : null,
                ["keywords"] = BuildHoverTips(relic.HoverTipsExcludingRelic)
            };
            if (relic.IsUsedUp)
                relicEntry["used_up"] = true;
            if (relic is Vambrace vambrace)
            {
                var bgProp = typeof(Vambrace).GetProperty("BlockGainedThisCombat", BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic);
                bool blockGained = bgProp?.GetValue(vambrace) is bool b ? b : !string.Equals(vambrace.Status.ToString(), "Active", StringComparison.OrdinalIgnoreCase);
                relicEntry["active"] = !blockGained;
            }
            relics.Add(relicEntry);
        }
        state["relics"] = relics;

        // Potions
        var potions = new List<Dictionary<string, object?>>();
        int slotIndex = 0;
        foreach (var potion in player.PotionSlots)
        {
            if (potion != null)
            {
                potions.Add(new Dictionary<string, object?>
                {
                    ["id"] = potion.Id.Entry,
                    ["name"] = SafeGetText(() => potion.Title),
                    ["description"] = SafeGetText(() => potion.DynamicDescription),
                    ["slot"] = slotIndex,
                    ["can_use_in_combat"] = potion.Usage == PotionUsage.CombatOnly || potion.Usage == PotionUsage.AnyTime,
                    ["target_type"] = potion.TargetType.ToString(),
                    ["keywords"] = BuildHoverTips(potion.ExtraHoverTips)
                });
            }
            slotIndex++;
        }
        state["potions"] = potions;
        state["max_potion_slots"] = player.MaxPotionCount;

        var deckCards = new List<Dictionary<string, object?>>();
        foreach (var card in player.Deck.Cards)
        {
            deckCards.Add(BuildCardInfo(card));
        }
        state["deck"] = deckCards;

        return state;
    }

    private static string GetCostDisplay(CardModel card)
        => card.EnergyCost.CostsX ? "X" : card.EnergyCost.GetAmountToSpend().ToString();

    private static string? GetStarCostDisplay(CardModel card)
    {
        if (card.HasStarCostX) return "X";
        if (card.CurrentStarCost >= 0) return card.GetStarCostWithModifiers().ToString();
        return null;
    }

    /// <summary>
    /// Builds the common card display fields shared across all card serialization contexts.
    /// Callers merge context-specific fields (e.g. index, can_play, target_type) on top.
    /// </summary>
    private static Dictionary<string, object?> BuildCardInfo(CardModel card, PileType pile = PileType.None)
    {
        var info = new Dictionary<string, object?>
        {
            ["id"] = card.Id.Entry,
            ["name"] = SafeGetText(() => card.Title),
            ["type"] = card.Type.ToString(),
            ["cost"] = GetCostDisplay(card),
            ["star_cost"] = GetStarCostDisplay(card),
            ["description"] = SafeGetCardDescription(card, pile),
            ["rarity"] = card.Rarity.ToString(),
            ["pool"] = SafeGetText(() => card.Pool?.Id.Entry),
            ["is_colorless"] = card.Pool?.IsColorless ?? false,
            ["is_upgraded"] = card.IsUpgraded,
            ["is_upgradable"] = card.IsUpgradable,
            ["keywords"] = BuildHoverTips(card.HoverTips)
        };
        if (card.CurrentUpgradeLevel > 0 || card.MaxUpgradeLevel > 1)
        {
            info["current_upgrade_level"] = card.CurrentUpgradeLevel;
            info["max_upgrade_level"] = card.MaxUpgradeLevel;
        }
        if (card.Enchantment != null)
            info["enchantment"] = card.Enchantment.Id.Entry;
        if (card.Affliction != null)
            info["affliction"] = card.Affliction.Id.Entry;
        return info;
    }

    private static object? ToStatNumber(decimal value)
    {
        if (value == decimal.Truncate(value) && value >= int.MinValue && value <= int.MaxValue)
            return (int)value;
        return (double)value;
    }

    private static Dictionary<string, object?> BuildCardStats(DynamicVarSet vars)
    {
        var stats = new Dictionary<string, object?>();
        foreach (var kv in vars)
        {
            var dv = kv.Value;
            if (dv is IfUpgradedVar || dv is StringVar || dv is BoolVar)
                continue;
            stats[kv.Key.ToLowerInvariant()] = ToStatNumber(dv.PreviewValue);
        }
        return stats;
    }

    private static int ExtractCardRepeat(DynamicVarSet vars)
    {
        foreach (var key in new[] { "CalculatedHits", "HitCount", "Repeat" })
        {
            if (vars.TryGetValue(key, out var dv) && dv.PreviewValue >= 1m && dv.PreviewValue <= int.MaxValue)
            {
                return (int)decimal.Truncate(dv.PreviewValue);
            }
        }
        return 1;
    }

    private static Dictionary<string, object?> BuildCardState(CardModel card, int index, IReadOnlyList<Creature>? aliveEnemies = null)
    {
        bool canPlayResult = card.CanPlay(out var unplayableReason, out _);

        var state = BuildCardInfo(card);
        state["index"] = index;
        state["description"] = SafeGetCardDescription(card); // hand cards use default pile
        state["target_type"] = card.TargetType.ToString();
        state["can_play"] = canPlayResult && unplayableReason == UnplayableReason.None;
        state["unplayable_reason"] = (!canPlayResult || unplayableReason != UnplayableReason.None) ? unplayableReason.ToString() : null;

        if (card.DynamicVars != null)
        {
            try
            {
                var baseVars = card.DynamicVars.Clone(card);
                card.UpdateDynamicVarPreview(CardPreviewMode.Normal, null, baseVars);
                var stats = BuildCardStats(baseVars);
                if (stats.Count > 0)
                    state["stats"] = stats;
            }
            catch { /* non-fatal during state transitions */ }

            if (card.Type == CardType.Attack
                && aliveEnemies != null
                && aliveEnemies.Count > 0
                && card.TargetType is TargetType.AnyEnemy or TargetType.AllEnemies or TargetType.RandomEnemy)
            {
                try
                {
                    var dbt = new List<Dictionary<string, object?>>();
                    for (int t = 0; t < aliveEnemies.Count; t++)
                    {
                        var targetVars = card.DynamicVars.Clone(card);
                        card.UpdateDynamicVarPreview(CardPreviewMode.Normal, aliveEnemies[t], targetVars);

                        decimal rawDmg;
                        if (targetVars.TryGetValue("CalculatedDamage", out var cdv))
                            rawDmg = cdv.PreviewValue;
                        else if (targetVars.TryGetValue("Damage", out var dv))
                            rawDmg = dv.PreviewValue;
                        else
                            continue;

                        int dmg = rawDmg <= 0m ? 0 : (rawDmg >= int.MaxValue ? int.MaxValue : (int)decimal.Truncate(rawDmg));
                        int repeat = ExtractCardRepeat(targetVars);
                        var row = new Dictionary<string, object?>
                        {
                            ["target_index"] = t,
                            ["damage"] = dmg
                        };
                        if (repeat > 1)
                        {
                            row["repeat"] = repeat;
                            row["total_damage"] = (long)dmg * repeat;
                        }
                        dbt.Add(row);
                    }
                    if (dbt.Count > 0)
                        state["damage_by_target"] = dbt;
                }
                catch { /* non-fatal during state transitions */ }
            }
        }

        if (card.IsMutable)
        {
            try
            {
                var props = card.ToSerializable()?.Props;
                if (props?.ints is { Count: > 0 })
                {
                    var ints = new List<Dictionary<string, object?>>();
                    foreach (var p in props.ints)
                    {
                        ints.Add(new Dictionary<string, object?>
                        {
                            ["name"] = p.name,
                            ["value"] = p.value
                        });
                    }
                    state["props"] = new Dictionary<string, object?> { ["ints"] = ints };
                }
            }
            catch { /* non-fatal during state transitions */ }
        }

        return state;
    }

    private static void AddPreviewCardsFromContainer(
        Godot.Control? container,
        List<Dictionary<string, object?>> previewCards)
    {
        if (container?.Visible != true)
            return;

        var cardHolders = FindAllSortedByPosition<NCardHolder>(container);
        if (cardHolders.Count > 0)
        {
            foreach (var holder in cardHolders)
            {
                var card = holder.CardModel;
                if (card == null) continue;

                var cardInfo = BuildCardInfo(card);
                cardInfo["index"] = previewCards.Count;
                previewCards.Add(cardInfo);
            }
            return;
        }

        foreach (var holder in FindAll<NPreviewCardHolder>(container))
        {
            var card = holder.CardModel;
            if (card == null) continue;

            var cardInfo = BuildCardInfo(card);
            cardInfo["index"] = previewCards.Count;
            previewCards.Add(cardInfo);
        }
    }

    private static List<Dictionary<string, object?>> BuildPileCardList(IEnumerable<CardModel> cards, PileType pile)
    {
        var list = new List<Dictionary<string, object?>>();
        foreach (var card in cards)
        {
            list.Add(BuildCardInfo(card, pile));
        }
        return list;
    }

    private static ICombatState? _stableEntityCombatState;
    private static readonly object _stableEntityLock = new();
    private static readonly Dictionary<uint, string> _stableEnemyEntityIds = new();
    private static readonly Dictionary<string, int> _stableEntityBaseCounts = new();

    private static void EnsureStableEntityMap(ICombatState combatState)
    {
        lock (_stableEntityLock)
        {
            if (!ReferenceEquals(_stableEntityCombatState, combatState))
            {
                _stableEntityCombatState = combatState;
                _stableEnemyEntityIds.Clear();
                _stableEntityBaseCounts.Clear();
            }
        }
    }

    private static string GetStableEnemyEntityId(ICombatState? combatState, Creature creature, Dictionary<string, int> entityCounts)
    {
        string baseId = creature.Monster?.Id.Entry ?? "unknown";
        if (combatState == null || !creature.CombatId.HasValue)
        {
            if (!entityCounts.TryGetValue(baseId, out int fallbackCnt))
                fallbackCnt = 0;
            entityCounts[baseId] = fallbackCnt + 1;
            return $"{baseId}_{fallbackCnt}";
        }

        lock (_stableEntityLock)
        {
            if (!ReferenceEquals(_stableEntityCombatState, combatState))
            {
                _stableEntityCombatState = combatState;
                _stableEnemyEntityIds.Clear();
                _stableEntityBaseCounts.Clear();
            }
            if (_stableEnemyEntityIds.TryGetValue(creature.CombatId.Value, out string? existingId))
            {
                return existingId;
            }
            if (!_stableEntityBaseCounts.TryGetValue(baseId, out int nextIdx))
                nextIdx = 0;
            _stableEntityBaseCounts[baseId] = nextIdx + 1;
            string stableId = $"{baseId}_{nextIdx}";
            _stableEnemyEntityIds[creature.CombatId.Value] = stableId;
            return stableId;
        }
    }

    private static Dictionary<string, object?> BuildEnemyState(Creature creature, Dictionary<string, int> entityCounts, ICombatState? combatState = null, int? index = null)
    {
        var monster = creature.Monster;
        string entityId = GetStableEnemyEntityId(combatState, creature, entityCounts);

        var state = new Dictionary<string, object?>
        {
            ["entity_id"] = entityId,
            ["combat_id"] = creature.CombatId,
            ["name"] = SafeGetText(() => monster?.Title),
            ["hp"] = creature.CurrentHp,
            ["max_hp"] = creature.MaxHp,
            ["block"] = creature.Block,
            ["status"] = BuildPowersState(creature)
        };
        if (index.HasValue)
            state["index"] = index.Value;
        if (creature.IsSecondaryEnemy || creature.Powers.Any(p => p is MinionPower))
            state["is_minion"] = true;

        // Intents
        bool hasDeathBlowIntent = false;
        // Intents
        if (monster?.NextMove is MoveState moveState)
        {
            var intents = new List<Dictionary<string, object?>>();
            foreach (var intent in moveState.Intents)
            {
                var intentTypeStr = intent.IntentType.ToString();
                if (string.Equals(intentTypeStr, "DeathBlow", StringComparison.OrdinalIgnoreCase))
                    hasDeathBlowIntent = true;
                var intentData = new Dictionary<string, object?>
                {
                    ["type"] = intentTypeStr
                };
                try
                {
                    var targets = creature.CombatState?.PlayerCreatures;
                    if (targets != null)
                    {
                        string label = intent.GetIntentLabel(targets, creature).GetFormattedText();
                        intentData["label"] = StripRichTextTags(label);

                        var hoverTip = intent.GetHoverTip(targets, creature);
                        if (hoverTip.Title != null)
                            intentData["title"] = StripRichTextTags(hoverTip.Title);
                        if (hoverTip.Description != null)
                            intentData["description"] = StripRichTextTags(hoverTip.Description);
                    }
                }
                catch { /* intent label may fail for some types */ }
                intents.Add(intentData);
            }
            state["intents"] = intents;
        }

        if (hasDeathBlowIntent || creature.CurrentHp >= 99_999_999 || creature.MaxHp >= 99_999_999)
        {
            state["is_dying"] = true;
        }

        var nextTurnForecast = BuildEnemyNextTurnForecast(creature);
        if (nextTurnForecast != null)
            state["next_turn_forecast"] = nextTurnForecast;

        return state;
    }

    private static Dictionary<string, object?> BuildEventState(EventRoom eventRoom, RunState runState)
    {
        var state = new Dictionary<string, object?>();

        var eventModel = eventRoom.LocalMutableEvent ?? eventRoom.CanonicalEvent;
        if (eventModel == null)
        {
            state["event_id"] = "";
            state["event_name"] = "";
            state["is_ancient"] = false;
            state["in_dialogue"] = false;
            state["body"] = "";
            state["options"] = new List<Dictionary<string, object?>>();
            return state;
        }
        bool isAncient = eventModel is AncientEventModel;
        state["event_id"] = eventModel.Id.Entry;
        state["event_name"] = SafeGetText(() => eventModel.Title);
        state["is_ancient"] = isAncient;

        // Check dialogue state for ancients
        bool inDialogue = false;
        var uiRoom = NEventRoom.Instance;
        if (isAncient && uiRoom != null)
        {
            var ancientLayout = FindFirst<NAncientEventLayout>(uiRoom);
            if (ancientLayout != null)
            {
                var hitbox = ancientLayout.GetNodeOrNull<NClickableControl>("%DialogueHitbox");
                inDialogue = hitbox != null && hitbox.Visible && hitbox.IsEnabled;
            }
        }
        state["in_dialogue"] = inDialogue;

        // Event body text (AncientEventModel has dialogue instead of an INITIAL.description entry,
        // so LocString may return the raw key "ancients.<ID>.pages.INITIAL.description")
        string bodyText = SafeGetText(() => eventModel.Description) ?? "";
        if (isAncient && (string.IsNullOrWhiteSpace(bodyText) || bodyText.StartsWith("ancients.", StringComparison.OrdinalIgnoreCase)))
        {
            var ancient = (AncientEventModel)eventModel;
            string? title = SafeGetText(() => ancient.Title);
            string? epithet = SafeGetText(() => ancient.Epithet);
            if (!string.IsNullOrWhiteSpace(epithet) && !epithet.StartsWith("ancients.", StringComparison.OrdinalIgnoreCase))
            {
                bodyText = !string.IsNullOrWhiteSpace(title) ? $"{title} — {epithet}" : epithet;
            }
            else if (!string.IsNullOrWhiteSpace(title) && !title.StartsWith("ancients.", StringComparison.OrdinalIgnoreCase))
            {
                bodyText = title;
            }
            else
            {
                bodyText = "";
            }
        }
        state["body"] = bodyText;

        // Options from UI
        var options = new List<Dictionary<string, object?>>();
        if (uiRoom != null)
        {
            var buttons = GetValidEventOptionButtons(uiRoom);
            int index = 0;
            foreach (var button in buttons)
            {
                var opt = button.Option;
                if (opt == null)
                    continue;
                var optData = new Dictionary<string, object?>
                {
                    ["index"] = index,
                    ["title"] = SafeGetText(() => opt.Title),
                    ["description"] = SafeGetText(() => opt.Description),
                    ["is_locked"] = opt.IsLocked,
                    ["is_proceed"] = opt.IsProceed,
                    ["was_chosen"] = opt.WasChosen
                };
                if (opt.Relic != null)
                {
                    optData["relic_name"] = SafeGetText(() => opt.Relic.Title);
                    optData["relic_description"] = SafeGetText(() => opt.Relic.DynamicDescription);
                }
                optData["keywords"] = BuildHoverTips(opt.HoverTips);
                options.Add(optData);
                index++;
            }
        }
        state["options"] = options;

        return state;
    }

    private static Dictionary<string, object?> BuildFakeMerchantState(EventRoom eventRoom, RunState runState)
    {
        var state = new Dictionary<string, object?>();
        // LocalMutableEvent holds the per-player mutable copy with populated inventory;
        // CanonicalEvent is the shared template which may not have it.
        var fakeMerchant = (eventRoom.LocalMutableEvent ?? eventRoom.CanonicalEvent) as FakeMerchant;
        if (fakeMerchant == null)
        {
            state["event_id"] = "FAKE_MERCHANT";
            state["event_name"] = "";
            state["started_fight"] = false;
            state["shop"] = new Dictionary<string, object?>
            {
                ["items"] = new List<Dictionary<string, object?>>(),
                ["is_open"] = false,
                ["can_proceed"] = false,
                ["available_actions"] = BuildShopAvailableActions(false),
                ["error"] = "Fake merchant is still initializing; retry in a moment."
            };
            return state;
        }

        state["event_id"] = fakeMerchant.Id.Entry;
        state["event_name"] = SafeGetText(() => fakeMerchant.Title);
        state["started_fight"] = fakeMerchant.StartedFight;

        // Find the NFakeMerchant UI node
        NFakeMerchant? fakeMerchantNode = null;
        try
        {
            var uiRoom = NEventRoom.Instance;
            if (uiRoom != null)
                fakeMerchantNode = FindFirst<NFakeMerchant>(uiRoom);
        }
        catch { /* UI tree may be mid-transition */ }

        if (fakeMerchant.StartedFight)
        {
            // After the foul potion fight, merchant is gone - just show proceed
            state["shop"] = new Dictionary<string, object?>
            {
                ["items"] = new List<Dictionary<string, object?>>(),
                ["can_proceed"] = true
            };
            state["message"] = "The fake merchant has been defeated. Proceed to map.";
            return state;
        }

        // Build shop inventory from the FakeMerchant model with transition-safe guards
        bool isOpen = false;
        try
        {
            isOpen = fakeMerchantNode != null
                && FindFirst<NMerchantInventory>(fakeMerchantNode)?.IsOpen == true;
        }
        catch { isOpen = false; }

        Dictionary<string, object?> shopState;
        try
        {
            shopState = BuildFakeMerchantShopItems(fakeMerchant.Inventory);
        }
        catch (Exception ex)
        {
            shopState = new Dictionary<string, object?>
            {
                ["items"] = new List<Dictionary<string, object?>>(),
                ["error"] = $"Fake merchant inventory is not ready yet ({ex.GetType().Name}); retry in a moment."
            };
        }

        shopState["is_open"] = isOpen;

        // Proceed button
        try
        {
            if (fakeMerchantNode != null)
            {
                var proceedButton = FindFirst<NProceedButton>(fakeMerchantNode);
                shopState["can_proceed"] = proceedButton?.IsEnabled ?? false;
            }
            else
            {
                shopState["can_proceed"] = false;
            }
        }
        catch
        {
            shopState["can_proceed"] = false;
        }
        shopState["available_actions"] = BuildShopAvailableActions(isOpen);

        state["shop"] = shopState;
        return state;
    }

    private static Dictionary<string, object?> BuildFakeMerchantShopItems(MerchantInventory? inventory)
    {
        var state = new Dictionary<string, object?>();

        if (inventory == null || inventory.RelicEntries == null)
        {
            state["items"] = new List<Dictionary<string, object?>>();
            state["error"] = "Fake merchant inventory is not ready yet; retry in a moment.";
            return state;
        }

        var validEntries = GetValidMerchantEntries(inventory, isFakeMerchant: true);
        var items = new List<Dictionary<string, object?>>();

        // FakeMerchant only sells relics (no cards, potions, or card removal)
        for (int index = 0; index < validEntries.Count; index++)
        {
            var entry = validEntries[index];
            var item = new Dictionary<string, object?>
            {
                ["index"] = index,
                ["category"] = "relic",
                ["price"] = entry.Cost,
                ["is_stocked"] = entry.IsStocked,
                ["can_afford"] = entry.EnoughGold
            };
            if (entry is MerchantRelicEntry relicEntry && relicEntry.Model is { } relic)
            {
                item["relic_id"] = relic.Id.Entry;
                item["relic_name"] = SafeGetText(() => relic.Title);
                item["relic_description"] = SafeGetText(() => relic.DynamicDescription);
                item["keywords"] = BuildHoverTips(relic.HoverTipsExcludingRelic);
            }
            items.Add(item);
        }

        state["items"] = items;
        return state;
    }

    private static Dictionary<string, object?> BuildRestSiteState(RestSiteRoom restSiteRoom, RunState runState)
    {
        var state = new Dictionary<string, object?>();
        var restUi = NRestSiteRoom.Instance;
        bool isAnimating = false;

        var options = new List<Dictionary<string, object?>>();
        int index = 0;
        foreach (var opt in restSiteRoom.Options)
        {
            NRestSiteButton? btn = null;
            try { btn = restUi?.GetButtonForOption(opt); }
            catch { }
            if (opt.IsEnabled && restUi != null && (btn == null || !IsLiveNode(btn) || !btn.IsEnabled))
                isAnimating = true;

            options.Add(new Dictionary<string, object?>
            {
                ["index"] = index,
                ["id"] = opt.OptionId,
                ["name"] = SafeGetText(() => opt.Title),
                ["description"] = SafeGetText(() => opt.Description),
                ["is_enabled"] = opt.IsEnabled
            });
            index++;
        }
        state["options"] = options;
        state["is_animating"] = isAnimating;

        var proceedButton = restUi?.ProceedButton;
        state["can_proceed"] = proceedButton?.IsEnabled ?? false;

        return state;
    }

    private static MerchantInventory? ResolveLocalMerchantInventory(MerchantRoom? merchantRoom)
    {
        try
        {
            var syncInv = RunManager.Instance?.MerchantSynchronizer?.GetLocalInventory();
            if (syncInv != null)
                return syncInv;
        }
        catch { /* fallback below */ }

        try
        {
            var uiInv = NMerchantRoom.Instance?.Inventory?.Inventory;
            if (uiInv != null)
                return uiInv;
        }
        catch { /* fallback below */ }

        if (merchantRoom != null)
        {
            try
            {
                var legacyMethod = merchantRoom.GetType().GetMethod("GetLocalInventory", Type.EmptyTypes);
                if (legacyMethod != null)
                    return legacyMethod.Invoke(merchantRoom, null) as MerchantInventory;
            }
            catch { /* ignore legacy fallback errors */ }
        }

        return null;
    }

    private static Dictionary<string, object?> BuildShopState(MerchantRoom merchantRoom, RunState runState)
    {
        var state = new Dictionary<string, object?>();
        bool isOpen = NMerchantRoom.Instance?.Inventory?.IsOpen ?? false;
        state["is_open"] = isOpen;
        state["available_actions"] = BuildShopAvailableActions(isOpen);

        try
        {
            var inventory = ResolveLocalMerchantInventory(merchantRoom);
            if (inventory == null)
            {
                state["items"] = new List<Dictionary<string, object?>>();
                state["can_proceed"] = NMerchantRoom.Instance?.ProceedButton?.IsEnabled ?? false;
                state["error"] =
                    "Shop inventory is not ready yet (null). Often happens right after entering the merchant from the map; retry in a moment.";
                return state;
            }

            PopulateShopItems(inventory, state);
        }
        catch (Exception ex)
        {
            state["items"] = new List<Dictionary<string, object?>>();
            state["error"] = $"Shop inventory unavailable: {ex.Message}";
        }

        var proceedButton = NMerchantRoom.Instance?.ProceedButton;
        state["can_proceed"] = proceedButton?.IsEnabled ?? false;

        return state;
    }

    private static void PopulateShopItems(MerchantInventory inventory, Dictionary<string, object?> state)
    {
        var validEntries = GetValidMerchantEntries(inventory, isFakeMerchant: false);
        var items = new List<Dictionary<string, object?>>();

        for (int index = 0; index < validEntries.Count; index++)
        {
            var entry = validEntries[index];
            var item = new Dictionary<string, object?>
            {
                ["index"] = index,
                ["price"] = entry.Cost,
                ["is_stocked"] = entry.IsStocked,
                ["can_afford"] = entry.EnoughGold
            };

            if (entry is MerchantCardEntry cardEntry)
            {
                item["category"] = "card";
                item["on_sale"] = cardEntry.IsOnSale;
                if (cardEntry.CreationResult?.Card is { } card)
                {
                    var cardInfo = BuildCardInfo(card);
                    item["card_id"] = cardInfo["id"];
                    item["card_name"] = cardInfo["name"];
                    item["card_type"] = cardInfo["type"];
                    item["card_cost"] = cardInfo["cost"];
                    item["card_star_cost"] = cardInfo["star_cost"];
                    item["card_rarity"] = cardInfo["rarity"];
                    item["card_description"] = cardInfo["description"];
                    item["keywords"] = cardInfo["keywords"];
                    item["is_upgraded"] = cardInfo.GetValueOrDefault("is_upgraded", false);
                    item["is_upgradable"] = cardInfo.GetValueOrDefault("is_upgradable", false);
                    if (cardInfo.TryGetValue("enchantment", out var ench))
                        item["enchantment"] = ench;
                    if (cardInfo.TryGetValue("affliction", out var affl))
                        item["affliction"] = affl;
                }
            }
            else if (entry is MerchantRelicEntry relicEntry)
            {
                item["category"] = "relic";
                if (relicEntry.Model is { } relic)
                {
                    item["relic_id"] = relic.Id.Entry;
                    item["relic_name"] = SafeGetText(() => relic.Title);
                    item["relic_description"] = SafeGetText(() => relic.DynamicDescription);
                    item["keywords"] = BuildHoverTips(relic.HoverTipsExcludingRelic);
                }
            }
            else if (entry is MerchantPotionEntry potionEntry)
            {
                item["category"] = "potion";
                if (potionEntry.Model is { } potion)
                {
                    item["potion_id"] = potion.Id.Entry;
                    item["potion_name"] = SafeGetText(() => potion.Title);
                    item["potion_description"] = SafeGetText(() => potion.DynamicDescription);
                    item["keywords"] = BuildHoverTips(potion.ExtraHoverTips);
                }
            }
            else if (entry is MerchantCardRemovalEntry)
            {
                item["category"] = "card_removal";
            }
            else
            {
                item["category"] = "unknown";
            }

            items.Add(item);
        }

        state["items"] = items;
    }

    private static List<Dictionary<string, object?>> BuildShopAvailableActions(bool isOpen)
    {
        return new List<Dictionary<string, object?>>
        {
            new()
            {
                ["action"] = "shop_purchase",
                ["parameter"] = "index",
                ["description"] = "Purchase an item from the shop items list."
            },
            new()
            {
                ["action"] = "proceed",
                ["description"] = isOpen
                    ? "Close the shop inventory. Call proceed again after it closes to leave the room."
                    : "Leave the shop room and return to the map."
            }
        };
    }

    private static Dictionary<string, object?> BuildMapState(RunState runState)
    {
        var state = new Dictionary<string, object?>();

        var map = runState.Map;
        var visitedCoords = runState.VisitedMapCoords;

        // Current position
        if (visitedCoords.Count > 0)
        {
            var cur = visitedCoords[visitedCoords.Count - 1];
            state["current_position"] = new Dictionary<string, object?>
            {
                ["col"] = cur.col, ["row"] = cur.row,
                ["type"] = map.GetPoint(cur)?.PointType.ToString()
            };
        }

        // Visited path
        var visited = new List<Dictionary<string, object?>>();
        foreach (var coord in visitedCoords)
        {
            visited.Add(new Dictionary<string, object?>
            {
                ["col"] = coord.col, ["row"] = coord.row,
                ["type"] = map.GetPoint(coord)?.PointType.ToString()
            });
        }
        state["visited"] = visited;

        // Next options - read travelable state from UI nodes
        var nextOptions = new List<Dictionary<string, object?>>();
        var mapScreen = NMapScreen.Instance;
        if (mapScreen != null)
        {
            var travelable = FindAll<NMapPoint>(mapScreen)
                .Where(mp => mp.State == MapPointState.Travelable && mp.Point != null)
                .OrderBy(mp => mp.Point!.coord.col)
                .ThenBy(mp => mp.Point!.coord.row)
                .ToList();

            int index = 0;
            foreach (var nmp in travelable)
            {
                var pt = nmp.Point;
                var option = new Dictionary<string, object?>
                {
                    ["index"] = index,
                    ["col"] = pt.coord.col,
                    ["row"] = pt.coord.row,
                    ["type"] = pt.PointType.ToString()
                };

                // 1-level lookahead
                var children = pt.Children
                    .OrderBy(c => c.coord.col)
                    .Select(c => new Dictionary<string, object?>
                    {
                        ["col"] = c.coord.col, ["row"] = c.coord.row,
                        ["type"] = c.PointType.ToString()
                    }).ToList();
                if (children.Count > 0)
                    option["leads_to"] = children;

                nextOptions.Add(option);
                index++;
            }
        }
        state["next_options"] = nextOptions;

        // Full map - all nodes organized for planning
        var nodes = new List<Dictionary<string, object?>>();

        // Starting point
        var start = map.StartingMapPoint;
        nodes.Add(BuildMapNode(start));

        // Grid nodes
        foreach (var pt in map.GetAllMapPoints())
            nodes.Add(BuildMapNode(pt));

        // Boss identity comes from the live act's EncounterModel — BossEncounter
        // throws if the act hasn't finished setup yet, so guard the access.
        EncounterModel? bossEncounter = null;
        try { bossEncounter = runState.Act.BossEncounter; } catch { }
        var secondBossEncounter = runState.Act.SecondBossEncounter;

        var primaryBossId = bossEncounter?.Id?.Entry;
        var primaryBossName = SafeGetText(() => bossEncounter?.Title);
        var bossNode = BuildMapNode(map.BossMapPoint);
        AddBossIdentity(bossNode, primaryBossId, primaryBossName);
        nodes.Add(bossNode);

        Dictionary<string, object?>? secondBoss = null;
        if (map.SecondBossMapPoint != null)
        {
            var secondBossId = secondBossEncounter?.Id?.Entry;
            var secondBossName = SafeGetText(() => secondBossEncounter?.Title);
            var secondBossNode = BuildMapNode(map.SecondBossMapPoint);
            AddBossIdentity(secondBossNode, secondBossId, secondBossName);
            nodes.Add(secondBossNode);
            secondBoss = BuildBossInfo(map.SecondBossMapPoint, secondBossId, secondBossName);
        }

        state["nodes"] = nodes;
        state["act_id"] = runState.Act?.Id?.Entry;
        var primaryBoss = BuildBossInfo(map.BossMapPoint, primaryBossId, primaryBossName);
        state["boss"] = primaryBoss;
        state["bosses"] = secondBoss != null
            ? new List<Dictionary<string, object?>> { primaryBoss, secondBoss }
            : new List<Dictionary<string, object?>> { primaryBoss };

        return state;
    }

    private static Dictionary<string, object?> BuildBossInfo(MapPoint pt, string? bossId, string? bossName)
    {
        var boss = new Dictionary<string, object?>
        {
            ["col"] = pt.coord.col,
            ["row"] = pt.coord.row
        };
        AddBossIdentity(boss, bossId, bossName);
        return boss;
    }

    private static void AddBossIdentity(Dictionary<string, object?> target, string? bossId, string? bossName)
    {
        if (string.IsNullOrWhiteSpace(bossId))
            return;

        target["id"] = bossId;
        if (!string.IsNullOrWhiteSpace(bossName))
            target["name"] = bossName;
    }

    private static Dictionary<string, object?> BuildMapNode(MapPoint pt)
    {
        return new Dictionary<string, object?>
        {
            ["col"] = pt.coord.col,
            ["row"] = pt.coord.row,
            ["type"] = pt.PointType.ToString(),
            ["children"] = pt.Children
                .OrderBy(c => c.coord.col)
                .Select(c => new List<int> { c.coord.col, c.coord.row })
                .ToList()
        };
    }

    private static Dictionary<string, object?> BuildRewardsState(NRewardsScreen rewardsScreen, RunState runState)
    {
        var state = new Dictionary<string, object?>();

        // Reward items
        var rewardButtons = GetValidRewardButtons(rewardsScreen);
        var items = new List<Dictionary<string, object?>>();
        for (int index = 0; index < rewardButtons.Count; index++)
        {
            var button = rewardButtons[index];
            var reward = button.Reward!;

            var item = new Dictionary<string, object?>
            {
                ["index"] = index,
                ["type"] = GetRewardTypeName(reward),
                ["description"] = SafeGetText(() => reward.Description)
            };

            // Type-specific details
            if (reward is GoldReward goldReward)
                item["gold_amount"] = goldReward.Amount;
            else if (reward is PotionReward potionReward && potionReward.Potion != null)
            {
                item["potion_id"] = potionReward.Potion.Id.Entry;
                item["potion_name"] = SafeGetText(() => potionReward.Potion.Title);
                item["potion_description"] = SafeGetText(() => potionReward.Potion.DynamicDescription);
            }
            else if (reward is RelicReward relicReward && relicReward.Relic != null)
            {
                item["relic_id"] = relicReward.Relic.Id.Entry;
                item["relic_name"] = SafeGetText(() => relicReward.Relic.Title);
                item["relic_description"] = SafeGetText(() => relicReward.Relic.DynamicDescription);
            }

            items.Add(item);
        }
        state["items"] = items;

        // Proceed button
        var proceedButton = FindFirst<NProceedButton>(rewardsScreen);
        state["can_proceed"] = proceedButton?.IsEnabled ?? false;

        return state;
    }

    private static Dictionary<string, object?> BuildCardRewardState(NCardRewardSelectionScreen cardScreen)
    {
        var state = new Dictionary<string, object?>();

        var cardHolders = GetValidCardRewardHolders(cardScreen);
        var cards = new List<Dictionary<string, object?>>();
        int index = 0;
        foreach (var holder in cardHolders)
        {
            var card = holder.CardModel;
            if (card == null) continue;

            var cardInfo = BuildCardInfo(card);
            cardInfo["index"] = index;
            cards.Add(cardInfo);
            index++;
        }
        state["cards"] = cards;

        var altButtons = FindAll<NCardRewardAlternativeButton>(cardScreen);
        var alternatives = new List<Dictionary<string, object?>>();
        var extraOptionsField = typeof(NCardRewardSelectionScreen).GetField(
            "_extraOptions",
            System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.NonPublic);
        var extraOptions = extraOptionsField?.GetValue(cardScreen) as System.Collections.IList;

        bool canReroll = false;
        bool canSacrifice = false;

        for (int i = 0; i < altButtons.Count; i++)
        {
            string optId = i == 0 ? "Skip" : $"ALT_{i}";
            string title = optId;
            if (extraOptions != null && i < extraOptions.Count && extraOptions[i] is MegaCrit.Sts2.Core.Entities.CardRewardAlternatives.CardRewardAlternative alt)
            {
                optId = alt.OptionId ?? optId;
                title = SafeGetText(() => alt.Title) ?? optId;
            }
            if (string.Equals(optId, "REROLL", StringComparison.OrdinalIgnoreCase))
                canReroll = true;
            else if (string.Equals(optId, "SACRIFICE", StringComparison.OrdinalIgnoreCase))
                canSacrifice = true;

            alternatives.Add(new Dictionary<string, object?>
            {
                ["index"] = i,
                ["option_id"] = optId,
                ["title"] = title
            });
        }

        state["can_skip"] = altButtons.Count > 0;
        state["can_reroll"] = canReroll;
        state["can_sacrifice"] = canSacrifice;
        state["alternatives"] = alternatives;

        return state;
    }

    private static Dictionary<string, object?> BuildCardSelectState(NCardGridSelectionScreen screen, RunState runState)
    {
        var state = new Dictionary<string, object?>();

        // Screen type
        state["screen_type"] = screen switch
        {
            NDeckTransformSelectScreen => "transform",
            NDeckUpgradeSelectScreen => "upgrade",
            NDeckCardSelectScreen => "select",
            NSimpleCardSelectScreen => "simple_select",
            _ => screen.GetType().Name
        };

        // Player summary
        // Prompt text from UI label
        var bottomLabel = screen.GetNodeOrNull("%BottomLabel");
        if (bottomLabel != null)
        {
            var textVariant = bottomLabel.Get("text");
            string? prompt = textVariant.VariantType != Godot.Variant.Type.Nil ? StripRichTextTags(textVariant.AsString()) : null;
            state["prompt"] = prompt;
        }

        // Selection bounds from screen preferences
        if (GetInstanceFieldValue(screen, "_prefs") is MegaCrit.Sts2.Core.CardSelection.CardSelectorPrefs prefs)
        {
            state["min_select"] = prefs.MinSelect;
            state["max_select"] = prefs.MaxSelect;
            state["target_count"] = prefs.MaxSelect;
        }

        // Full underlying card list (virtual-scrolled grids only instantiate ~25 NGridCardHolder nodes)
        var gridCards = GetCardGridSelectionCards(screen, out _);
        var cards = new List<Dictionary<string, object?>>(gridCards.Count);
        for (int i = 0; i < gridCards.Count; i++)
        {
            var cardInfo = BuildCardInfo(gridCards[i]);
            cardInfo["index"] = i;
            cards.Add(cardInfo);
        }
        state["cards"] = cards;

        // Surface the current grid selection so clients can continue multi-card
        // choices even when selecting the first card does not otherwise change
        // the screen state. The game keeps the selected card models in a private
        // collection on the selection screen.
        var selectedCards = new List<Dictionary<string, object?>>();
        if (GetInstanceFieldValue(screen, "_selectedCards") is System.Collections.IEnumerable selectedItems)
        {
            foreach (var selectedItem in selectedItems)
            {
                object? selectedModel = selectedItem;
                if (selectedItem is NGridCardHolder selectedHolder)
                    selectedModel = selectedHolder.CardModel;
                else if (selectedItem != null)
                {
                    var cardModelProperty = selectedItem.GetType().GetProperty(
                        "CardModel",
                        System.Reflection.BindingFlags.Instance |
                        System.Reflection.BindingFlags.Public |
                        System.Reflection.BindingFlags.NonPublic);
                    selectedModel = cardModelProperty?.GetValue(selectedItem) ?? selectedItem;
                }

                int selectedIndex = gridCards.FindIndex(card => ReferenceEquals(card, selectedModel));
                if (selectedIndex < 0)
                    continue;

                var selectedCard = gridCards[selectedIndex];
                selectedCards.Add(new Dictionary<string, object?>
                {
                    ["index"] = selectedIndex,
                    ["name"] = SafeGetText(() => selectedCard.Title) ?? "unknown"
                });
            }
        }
        state["selected_cards"] = selectedCards;
        state["selected_count"] = selectedCards.Count;

        // Preview container showing? (selection complete, awaiting confirm)
        // Upgrade screens use UpgradeSinglePreviewContainer / UpgradeMultiPreviewContainer;
        // NDeckEnchantSelectScreen auto-opens EnchantSingle/EnchantMulti containers.
        var previewSingle = screen.GetNodeOrNull<Godot.Control>("%UpgradeSinglePreviewContainer");
        var previewMulti = screen.GetNodeOrNull<Godot.Control>("%UpgradeMultiPreviewContainer");
        var previewGeneric = screen.GetNodeOrNull<Godot.Control>("%PreviewContainer");
        var previewEnchantSingle = screen.GetNodeOrNull<Godot.Control>("%EnchantSinglePreviewContainer");
        var previewEnchantMulti = screen.GetNodeOrNull<Godot.Control>("%EnchantMultiPreviewContainer");
        bool previewShowing = (previewSingle?.Visible ?? false)
                            || (previewMulti?.Visible ?? false)
                            || (previewGeneric?.Visible ?? false)
                            || (previewEnchantSingle?.Visible ?? false)
                            || (previewEnchantMulti?.Visible ?? false);
        state["preview_showing"] = previewShowing;
        if (previewShowing)
        {
            var previewCards = new List<Dictionary<string, object?>>();
            AddPreviewCardsFromContainer(previewSingle, previewCards);
            AddPreviewCardsFromContainer(previewMulti, previewCards);
            AddPreviewCardsFromContainer(previewGeneric, previewCards);
            AddPreviewCardsFromContainer(previewEnchantSingle, previewCards);
            AddPreviewCardsFromContainer(previewEnchantMulti, previewCards);
            state["preview_cards"] = previewCards;
        }

        // Button states - when a preview is open, cancel goes through the
        // preview container's Cancel / PreviewCancel button (same path as
        // the action handler), not the top-level %Close button.
        bool canCancel = false;
        if (previewShowing)
        {
            foreach (var container in new[] { previewSingle, previewMulti, previewGeneric, previewEnchantSingle, previewEnchantMulti })
            {
                if (container?.Visible == true)
                {
                    var cancelBtn = container.GetNodeOrNull<NBackButton>("Cancel")
                                    ?? container.GetNodeOrNull<NBackButton>("%PreviewCancel");
                    if (cancelBtn?.IsEnabled == true) { canCancel = true; break; }
                }
            }
        }
        if (!canCancel)
        {
            var closeButton = screen.GetNodeOrNull<NBackButton>("%Close");
            canCancel = closeButton?.IsEnabled ?? false;
        }
        state["can_cancel"] = canCancel;

        // Confirm button - search all preview containers and main screen
        bool canConfirm = false;
        foreach (var container in new[] { previewSingle, previewMulti, previewGeneric, previewEnchantSingle, previewEnchantMulti })
        {
            if (container?.Visible == true)
            {
                var confirm = container.GetNodeOrNull<NConfirmButton>("Confirm")
                              ?? container.GetNodeOrNull<NConfirmButton>("%PreviewConfirm");
                if (confirm?.IsEnabled == true) { canConfirm = true; break; }
            }
        }
        if (!canConfirm)
        {
            var mainConfirm = screen.GetNodeOrNull<NConfirmButton>("Confirm")
                              ?? screen.GetNodeOrNull<NConfirmButton>("%Confirm");
            if (mainConfirm?.IsEnabled == true) canConfirm = true;
        }
        // Fallback: search entire screen tree for any enabled confirm button
        // (covers subclasses like NDeckEnchantSelectScreen)
        if (!canConfirm)
        {
            canConfirm = FindAll<NConfirmButton>(screen).Any(b => b.IsEnabled && b.IsVisibleInTree());
        }
        state["can_confirm"] = canConfirm;

        // Expose non-card controls explicitly so API clients do not mistake
        // the selected card for the only available next action.
        var availableActions = new List<Dictionary<string, object?>>
        {
            new()
            {
                ["action"] = "select_card",
                ["parameter"] = "index",
                ["description"] = previewShowing
                    ? "Compatibility fallback: selecting again confirms the open preview. Prefer confirm_selection."
                    : "Select a card from the cards list."
            }
        };
        if (canConfirm)
        {
            availableActions.Add(new Dictionary<string, object?>
            {
                ["action"] = "confirm_selection",
                ["description"] = "Confirm the selected card(s) and leave this selection step."
            });
        }
        if (canCancel)
        {
            availableActions.Add(new Dictionary<string, object?>
            {
                ["action"] = "cancel_selection",
                ["description"] = previewShowing
                    ? "Return to the card grid without confirming."
                    : "Close or cancel the card selection screen."
            });
        }
        state["available_actions"] = availableActions;

        return state;
    }

    private static Dictionary<string, object?> BuildChooseCardState(NChooseACardSelectionScreen screen, RunState runState)
    {
        var state = new Dictionary<string, object?>();
        state["screen_type"] = "choose";

        state["prompt"] = "Choose a card.";

        var cardHolders = GetValidChooseCardHolders(screen);
        var cards = new List<Dictionary<string, object?>>();
        for (int index = 0; index < cardHolders.Count; index++)
        {
            var holder = cardHolders[index];
            var cardInfo = BuildCardInfo(holder.CardModel!);
            cardInfo["index"] = index;
            cards.Add(cardInfo);
        }
        state["cards"] = cards;

        var skipButton = screen.GetNodeOrNull<NClickableControl>("SkipButton");
        state["can_skip"] = skipButton?.IsEnabled == true && skipButton.Visible;
        state["preview_showing"] = false;
        state["can_confirm"] = false;
        state["can_cancel"] = state["can_skip"];

        return state;
    }

    private static Dictionary<string, object?> BuildBundleSelectState(NChooseABundleSelectionScreen screen, RunState runState)
    {
        var state = new Dictionary<string, object?>();
        state["screen_type"] = "bundle";

        state["prompt"] = "Choose a bundle.";

        var bundles = new List<Dictionary<string, object?>>();
        int index = 0;
        foreach (var bundle in FindAll<NCardBundle>(screen))
        {
            var cards = new List<Dictionary<string, object?>>();
            int cardIndex = 0;
            foreach (var card in bundle.Bundle)
            {
                var cardInfo = BuildCardInfo(card);
                cardInfo["index"] = cardIndex;
                cards.Add(cardInfo);
                cardIndex++;
            }

            bundles.Add(new Dictionary<string, object?>
            {
                ["index"] = index,
                ["card_count"] = cards.Count,
                ["cards"] = cards
            });
            index++;
        }
        state["bundles"] = bundles;

        var previewContainer = screen.GetNodeOrNull<Godot.Control>("%BundlePreviewContainer");
        bool previewShowing = previewContainer?.Visible == true;
        state["preview_showing"] = previewShowing;

        var previewCards = new List<Dictionary<string, object?>>();
        var previewCardsContainer = screen.GetNodeOrNull<Godot.Control>("%Cards");
        if (previewCardsContainer != null)
        {
            int previewIndex = 0;
            foreach (var holder in FindAll<NPreviewCardHolder>(previewCardsContainer))
            {
                var card = holder.CardModel;
                if (card == null) continue;

                var cardInfo = BuildCardInfo(card);
                cardInfo["index"] = previewIndex;
                previewCards.Add(cardInfo);
                previewIndex++;
            }
        }
        state["preview_cards"] = previewCards;

        var cancelButton = screen.GetNodeOrNull<NBackButton>("%Cancel");
        var confirmButton = screen.GetNodeOrNull<NConfirmButton>("%Confirm");
        state["can_cancel"] = cancelButton?.IsEnabled == true;
        state["can_confirm"] = confirmButton?.IsEnabled == true;
        var availableActions = new List<Dictionary<string, object?>>();
        if (!previewShowing)
        {
            availableActions.Add(new Dictionary<string, object?>
            {
                ["action"] = "select_bundle",
                ["parameter"] = "index",
                ["description"] = "Open a bundle preview from the bundles list."
            });
        }
        if (previewShowing && confirmButton?.IsEnabled == true)
        {
            availableActions.Add(new Dictionary<string, object?>
            {
                ["action"] = "confirm_bundle_selection",
                ["description"] = "Confirm the previewed bundle and finish this selection step."
            });
        }
        if (previewShowing && cancelButton?.IsEnabled == true)
        {
            availableActions.Add(new Dictionary<string, object?>
            {
                ["action"] = "cancel_bundle_selection",
                ["description"] = "Close the bundle preview and return to the bundle list."
            });
        }
        state["available_actions"] = availableActions;

        return state;
    }

    private static Dictionary<string, object?> BuildHandSelectState(NPlayerHand hand, RunState runState)
    {
        var state = new Dictionary<string, object?>();

        // Mode
        state["mode"] = hand.CurrentMode switch
        {
            NPlayerHand.Mode.SimpleSelect => "simple_select",
            NPlayerHand.Mode.UpgradeSelect => "upgrade_select",
            _ => hand.CurrentMode.ToString()
        };

        // Selection bounds from NPlayerHand._prefs (CardSelectorPrefs)
        try
        {
            var prefsField = typeof(NPlayerHand).GetField("_prefs", BindingFlags.Instance | BindingFlags.NonPublic);
            if (prefsField != null && prefsField.GetValue(hand) is CardSelectorPrefs prefs)
            {
                state["min_select"] = prefs.MinSelect;
                state["max_select"] = prefs.MaxSelect;
            }
        }
        catch { /* non-fatal if field absent */ }

        // Prompt text from %SelectionHeader
        var headerLabel = hand.GetNodeOrNull<Godot.Control>("%SelectionHeader");
        if (headerLabel != null)
        {
            var textVariant = headerLabel.Get("text");
            string? prompt = textVariant.VariantType != Godot.Variant.Type.Nil
                ? StripRichTextTags(textVariant.AsString())
                : null;
            state["prompt"] = prompt;
        }

        // Selectable cards (visible holders in the hand)
        var selectableCards = new List<Dictionary<string, object?>>();
        int index = 0;
        foreach (var holder in GetValidHandActiveHolders(hand))
        {
            var card = holder.CardModel;
            if (card == null) continue;

            var cardInfo = BuildCardInfo(card);
            cardInfo["index"] = index;
            cardInfo["description"] = SafeGetCardDescription(card); // hand cards use default pile
            selectableCards.Add(cardInfo);
            index++;
        }
        state["cards"] = selectableCards;

        // Already-selected cards (in the SelectedHandCardContainer)
        var selectedContainer = hand.GetNodeOrNull<Godot.Control>("%SelectedHandCardContainer");
        if (selectedContainer != null)
        {
            var selectedCards = new List<Dictionary<string, object?>>();
            var selectedHolders = FindAll<NSelectedHandCardHolder>(selectedContainer);
            int selIdx = 0;
            foreach (var holder in selectedHolders)
            {
                var card = holder.CardModel;
                if (card == null) continue;
                selectedCards.Add(new Dictionary<string, object?>
                {
                    ["index"] = selIdx,
                    ["name"] = SafeGetText(() => card.Title)
                });
                selIdx++;
            }
            if (selectedCards.Count > 0)
                state["selected_cards"] = selectedCards;
        }

        // Confirm button state
        var confirmBtn = hand.GetNodeOrNull<NConfirmButton>("%SelectModeConfirmButton");
        bool canConfirm = confirmBtn?.IsEnabled ?? false;
        state["can_confirm"] = canConfirm;

        var availableActions = new List<Dictionary<string, object?>>();
        bool upgradeReadyToConfirm = hand.CurrentMode == NPlayerHand.Mode.UpgradeSelect && canConfirm;
        if (!upgradeReadyToConfirm)
        {
            availableActions.Add(new Dictionary<string, object?>
            {
                ["action"] = "combat_select_card",
                ["parameter"] = "card_index",
                ["description"] = "Select a card from the selectable hand cards."
            });
        }
        if (canConfirm)
        {
            availableActions.Add(new Dictionary<string, object?>
            {
                ["action"] = "combat_confirm_selection",
                ["description"] = "Confirm the currently selected card(s) and finish this selection step."
            });
        }
        state["available_actions"] = availableActions;

        return state;
    }

    private static Dictionary<string, object?> BuildRelicSelectState(NChooseARelicSelection screen, RunState runState)
    {
        var state = new Dictionary<string, object?>();

        state["prompt"] = "Choose a relic.";

        var relicHolders = GetValidRelicSelectionHolders(screen);
        var relics = new List<Dictionary<string, object?>>();
        int index = 0;
        foreach (var holder in relicHolders)
        {
            var relic = holder.Relic?.Model;
            if (relic == null) continue;

            relics.Add(new Dictionary<string, object?>
            {
                ["index"] = index,
                ["id"] = relic.Id.Entry,
                ["name"] = SafeGetText(() => relic.Title),
                ["description"] = SafeGetText(() => relic.DynamicDescription),
                ["rarity"] = relic.Rarity.ToString(),
                ["keywords"] = BuildHoverTips(relic.HoverTipsExcludingRelic)
            });
            index++;
        }
        state["relics"] = relics;

        var skipButton = screen.GetNodeOrNull<NClickableControl>("SkipButton");
        state["can_skip"] = skipButton?.IsEnabled == true && skipButton.Visible;

        return state;
    }

    private static Dictionary<string, object?> BuildCrystalSphereState(NCrystalSphereScreen screen, RunState runState)
    {
        var state = new Dictionary<string, object?>();

        var instructionsTitle = screen.GetNodeOrNull<Godot.Control>("%InstructionsTitle");
        if (instructionsTitle != null)
        {
            var textVariant = instructionsTitle.Get("text");
            if (textVariant.VariantType != Godot.Variant.Type.Nil)
                state["instructions_title"] = StripRichTextTags(textVariant.AsString());
        }

        var instructionsDescription = screen.GetNodeOrNull<Godot.Control>("%InstructionsDescription");
        if (instructionsDescription != null)
        {
            var textVariant = instructionsDescription.Get("text");
            if (textVariant.VariantType != Godot.Variant.Type.Nil)
                state["instructions_description"] = StripRichTextTags(textVariant.AsString());
        }

        var cells = FindAll<NCrystalSphereCell>(screen);
        state["grid_width"] = cells.Count > 0 ? cells.Max(c => c.Entity.X) + 1 : 0;
        state["grid_height"] = cells.Count > 0 ? cells.Max(c => c.Entity.Y) + 1 : 0;

        var cellStates = new List<Dictionary<string, object?>>();
        var clickableCells = new List<Dictionary<string, object?>>();
        foreach (var cell in cells.OrderBy(c => c.Entity.Y).ThenBy(c => c.Entity.X))
        {
            var cellState = new Dictionary<string, object?>
            {
                ["x"] = cell.Entity.X,
                ["y"] = cell.Entity.Y,
                ["is_hidden"] = cell.Entity.IsHidden,
                ["is_clickable"] = cell.Entity.IsHidden && cell.Visible,
                ["is_highlighted"] = cell.Entity.IsHighlighted,
                ["is_hovered"] = cell.Entity.IsHovered
            };

            if (!cell.Entity.IsHidden && cell.Entity.Item != null)
            {
                cellState["item_type"] = cell.Entity.Item.GetType().Name;
                cellState["is_good"] = cell.Entity.Item.IsGood;
            }

            cellStates.Add(cellState);
            if (cell.Entity.IsHidden && cell.Visible)
            {
                clickableCells.Add(new Dictionary<string, object?>
                {
                    ["x"] = cell.Entity.X,
                    ["y"] = cell.Entity.Y
                });
            }
        }
        state["cells"] = cellStates;
        state["clickable_cells"] = clickableCells;

        var revealedItems = new List<Dictionary<string, object?>>();
        foreach (var item in cells
                     .Where(c => !c.Entity.IsHidden && c.Entity.Item != null)
                     .Select(c => c.Entity.Item!)
                     .Distinct())
        {
            revealedItems.Add(new Dictionary<string, object?>
            {
                ["item_type"] = item.GetType().Name,
                ["x"] = item.Position.X,
                ["y"] = item.Position.Y,
                ["width"] = item.Size.X,
                ["height"] = item.Size.Y,
                ["is_good"] = item.IsGood
            });
        }
        state["revealed_items"] = revealedItems;

        var bigButton = screen.GetNodeOrNull<Godot.Control>("%BigDivinationButton");
        var smallButton = screen.GetNodeOrNull<Godot.Control>("%SmallDivinationButton");
        bool bigVisible = bigButton?.Visible == true;
        bool smallVisible = smallButton?.Visible == true;
        bool bigActive = bigButton?.GetNodeOrNull<Godot.Control>("%Outline")?.Visible == true;
        bool smallActive = smallButton?.GetNodeOrNull<Godot.Control>("%Outline")?.Visible == true;

        state["tool"] = bigActive ? "big" : smallActive ? "small" : "none";
        state["can_use_big_tool"] = bigVisible;
        state["can_use_small_tool"] = smallVisible;

        var divinationsLeft = screen.GetNodeOrNull<Godot.Control>("%DivinationsLeft");
        if (divinationsLeft != null)
        {
            var textVariant = divinationsLeft.Get("text");
            if (textVariant.VariantType != Godot.Variant.Type.Nil)
                state["divinations_left_text"] = StripRichTextTags(textVariant.AsString());
        }

        state["can_proceed"] = FindCrystalSphereProceedButton(screen) != null;

        return state;
    }

    private static Dictionary<string, object?> BuildTreasureState(TreasureRoom treasureRoom, RunState runState)
    {
        var state = new Dictionary<string, object?>();

        var treasureUI = FindFirst<NTreasureRoom>(
            ((Godot.SceneTree)Godot.Engine.GetMainLoop()).Root);

        if (treasureUI == null)
        {
            state["message"] = "Treasure room loading...";
            return state;
        }

        // Auto-open chest if not yet opened and safe to interact
        var chestButton = treasureUI.GetNodeOrNull<NClickableControl>("Chest");
        if (chestButton is { IsEnabled: true } && IsLiveNode(chestButton) && IsControlVisibleInTree(chestButton))
        {
            chestButton.ForceClick();
            state["message"] = "Opening chest...";
            state["can_proceed"] = treasureUI.ProceedButton?.IsEnabled ?? false;
            return state;
        }

        // Show relics available for picking
        var relicCollection = treasureUI.GetNodeOrNull<NTreasureRoomRelicCollection>("%RelicCollection");
        if (relicCollection?.Visible == true)
        {
            var holders = GetValidTreasureRelicHolders(relicCollection);

            var relics = new List<Dictionary<string, object?>>();
            int index = 0;
            foreach (var holder in holders)
            {
                var relic = holder.Relic?.Model;
                if (relic == null) continue;
                relics.Add(new Dictionary<string, object?>
                {
                    ["index"] = index,
                    ["id"] = relic.Id.Entry,
                    ["name"] = SafeGetText(() => relic.Title),
                    ["description"] = SafeGetText(() => relic.DynamicDescription),
                    ["rarity"] = relic.Rarity.ToString(),
                    ["keywords"] = BuildHoverTips(relic.HoverTipsExcludingRelic)
                });
                index++;
            }
            state["relics"] = relics;
        }

        state["can_proceed"] = treasureUI.ProceedButton?.IsEnabled ?? false;

        return state;
    }

    private static string GetRewardTypeName(Reward reward) => reward switch
    {
        GoldReward => "gold",
        PotionReward => "potion",
        RelicReward => "relic",
        CardReward => "card",
        SpecialCardReward => "special_card",
        CardRemovalReward => "card_removal",
        _ => reward.GetType().Name.ToLower()
    };

    private static List<Dictionary<string, object?>> BuildPowersState(Creature creature)
    {
        var powers = new List<Dictionary<string, object?>>();
        foreach (var power in creature.Powers)
        {
            if (!power.IsVisible) continue;

            string? resolvedDesc = null;
            var extraTips = new List<IHoverTip>();

            // Per-power inner try/catch: HoverTips getter calls into game engine code
            // (LocString resolution, DynamicVars, virtual ExtraHoverTips) that can
            // throw during state transitions. Wrap tooltip resolution separately so
            // failures fall back to SmartDescription instead of dropping the power.
            try
            {
                var allTips = power.HoverTips.ToList();
                foreach (var tip in allTips)
                {
                    if (tip.Id == power.Id.ToString())
                    {
                        if (tip is HoverTip ht && ht.Description != null)
                            resolvedDesc = StripRichTextTags(ht.Description);
                    }
                    else
                    {
                        extraTips.Add(tip);
                    }
                }
            }
            catch { /* tooltip resolution failed; fall back to SmartDescription */ }

            resolvedDesc ??= SafeGetText(() => power.SmartDescription);

            try
            {
                var powerEntry = new Dictionary<string, object?>
                {
                    ["id"] = power.Id.Entry,
                    ["name"] = SafeGetText(() => power.Title),
                    ["amount"] = power.DisplayAmount,
                    ["type"] = power.Type.ToString(),
                    ["description"] = resolvedDesc,
                    ["keywords"] = BuildHoverTips(extraTips)
                };
                if (power is SurroundedPower surroundedPower)
                {
                    powerEntry["facing"] = surroundedPower.Facing.ToString().ToLowerInvariant();
                }
                powers.Add(powerEntry);
            }
            catch { /* skip this power only if basic properties throw */ }
        }
        return powers;
    }

    private static List<Dictionary<string, object?>> BuildPetsState(Player player)
    {
        var pets = new List<Dictionary<string, object?>>();
        var combatState = player.PlayerCombatState;
        if (combatState == null) return pets;

        // Check Osty specifically (Byrdpip/PaelsLegion are cosmetic with no real combat state)
        var osty = combatState.GetPet<Osty>();
        if (osty != null)
        {
            pets.Add(new Dictionary<string, object?>
            {
                ["id"] = osty.Monster?.Id.Entry ?? "OSTY",
                ["name"] = SafeGetText(() => osty.Monster?.Title) ?? "Osty",
                ["alive"] = osty.IsAlive,
                ["hp"] = osty.CurrentHp,
                ["max_hp"] = osty.MaxHp,
                ["block"] = osty.Block,
                ["status"] = BuildPowersState(osty)
            });
        }

        return pets;
    }
}
