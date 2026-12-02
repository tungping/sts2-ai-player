using System;
using System.Collections;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using MegaCrit.Sts2.Core.Entities.Creatures;
using MegaCrit.Sts2.Core.Entities.Encounters;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.MonsterMoves;
using MegaCrit.Sts2.Core.MonsterMoves.Intents;
using MegaCrit.Sts2.Core.MonsterMoves.MonsterMoveStateMachine;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;

namespace STS2_MCP;

public static partial class McpMod
{
    private static readonly object _actPoolCacheLock = new();
    private static readonly Dictionary<string, Dictionary<string, object?>> _actPoolStaticCache = new(StringComparer.OrdinalIgnoreCase);

    private static readonly object _condBranchReflectLock = new();
    private static PropertyInfo? _condBranchStatesProp;
    private static Type? _condBranchType;
    private static FieldInfo? _condBranchIdField;
    private static MethodInfo? _condBranchEvalMethod;
    private static PropertyInfo? _actWeakEncountersProp;

    private static IEnumerable? GetConditionalBranches(ConditionalBranchState cbs)
    {
        lock (_condBranchReflectLock)
        {
            _condBranchStatesProp ??= typeof(ConditionalBranchState).GetProperty(
                "States",
                BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance);
        }
        return _condBranchStatesProp?.GetValue(cbs) as IEnumerable;
    }

    private static int GetActWeakEncounterCount(ActModel act, string actId)
    {
        try
        {
            lock (_condBranchReflectLock)
            {
                _actWeakEncountersProp ??= typeof(ActModel).GetProperty(
                    "NumberOfWeakEncounters",
                    BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance);
            }
            if (_actWeakEncountersProp?.GetValue(act) is int cnt && cnt > 0)
                return cnt;
        }
        catch { }

        return actId.IndexOf("HIVE", StringComparison.OrdinalIgnoreCase) >= 0 ||
               actId.IndexOf("GLORY", StringComparison.OrdinalIgnoreCase) >= 0
            ? 2
            : 3;
    }

    private static (string? Id, float Score) EvaluateConditionalBranch(object branch)
    {
        var bt = branch.GetType();
        lock (_condBranchReflectLock)
        {
            if (_condBranchType != bt)
            {
                _condBranchType = bt;
                _condBranchIdField = bt.GetField("id", BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance);
                _condBranchEvalMethod = bt.GetMethod("Evaluate", BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance);
            }
        }
        string? branchId = _condBranchIdField?.GetValue(branch) as string;
        float score = 0f;
        try
        {
            if (_condBranchEvalMethod?.Invoke(branch, null) is float f)
                score = f;
        }
        catch
        {
            score = 0f;
        }
        return (branchId, score);
    }

    private static float ComputeRandomBranchWeight(
        RandomBranchState.StateWeight sw,
        MonsterMoveStateMachine machine,
        IReadOnlyList<MonsterState> stateLog)
    {
        if (!machine.States.TryGetValue(sw.stateId, out var targetState))
            return 0f;

        float repeatMult = 1f;
        if (sw.repeatType == MoveRepeatType.UseOnlyOnce)
        {
            if (stateLog.Contains(targetState))
                repeatMult = 0f;
        }
        else if (sw.repeatType != MoveRepeatType.CanRepeatForever)
        {
            int limit = sw.repeatType == MoveRepeatType.CannotRepeat ? 1 : Math.Max(1, sw.maxTimes);
            if (stateLog.Count >= limit)
            {
                bool allSame = true;
                for (int i = 0; i < limit; i++)
                {
                    if (!Equals(stateLog[stateLog.Count - 1 - i], targetState))
                    {
                        allSame = false;
                        break;
                    }
                }
                if (allSame)
                    repeatMult = 0f;
            }
        }

        if (repeatMult <= 0f)
            return 0f;

        if (sw.cooldown > 0)
        {
            var recentMoves = stateLog.Where(s => s.IsMove).Reverse().Take(sw.cooldown);
            if (recentMoves.Any(s => string.Equals(s.Id, sw.stateId, StringComparison.Ordinal)))
                return 0f;
        }

        float baseWeight = 0f;
        try
        {
            baseWeight = sw.GetWeight();
        }
        catch
        {
            baseWeight = 0f;
        }
        if (float.IsNaN(baseWeight) || float.IsInfinity(baseWeight) || baseWeight <= 0f)
            return 0f;

        return repeatMult * baseWeight;
    }

    private static Dictionary<string, object?> BuildForecastMoveEntry(
        MoveState moveState,
        Creature creature,
        IReadOnlyList<Creature>? targets,
        double prob,
        bool isConditionalAlt)
    {
        var intents = new List<Dictionary<string, object?>>();
        var intentTypes = new List<string>();
        int totalDamage = 0;
        int maxRepeats = 0;

        foreach (var intent in moveState.Intents)
        {
            var itype = intent.IntentType.ToString();
            intentTypes.Add(itype);
            var item = new Dictionary<string, object?>
            {
                ["type"] = itype
            };

            if (intent is AttackIntent atk)
            {
                int singleDmg = 0;
                int reps = 1;
                int totDmg = 0;
                try
                {
                    reps = Math.Max(1, atk.Repeats);
                    if (targets != null)
                    {
                        singleDmg = Math.Max(0, atk.GetSingleDamage(targets, creature));
                        totDmg = Math.Max(0, atk.GetTotalDamage(targets, creature));
                    }
                    else
                    {
                        decimal baseCalc = atk.DamageCalc != null ? atk.DamageCalc() : 0m;
                        singleDmg = Math.Max(0, (int)Math.Floor(baseCalc));
                        totDmg = singleDmg * reps;
                    }
                }
                catch { }
                totalDamage += totDmg;
                if (reps > maxRepeats)
                    maxRepeats = reps;
                item["single_damage"] = singleDmg;
                item["repeats"] = reps;
                item["total_damage"] = totDmg;
            }
            else if (intent is StatusIntent statusIntent)
            {
                try
                {
                    if (statusIntent.CardCount > 0)
                        item["card_count"] = statusIntent.CardCount;
                }
                catch { }
            }

            try
            {
                if (targets != null)
                {
                    string label = intent.GetIntentLabel(targets, creature).GetFormattedText();
                    var cleanLabel = StripRichTextTags(label);
                    if (!string.IsNullOrEmpty(cleanLabel))
                        item["label"] = cleanLabel;
                }
            }
            catch { }

            intents.Add(item);
        }

        var entry = new Dictionary<string, object?>
        {
            ["move_id"] = moveState.StateId ?? moveState.Id,
            ["prob"] = Math.Round(prob, 4),
            ["total_damage"] = totalDamage,
            ["repeats"] = maxRepeats > 0 ? maxRepeats : (totalDamage > 0 ? 1 : 0),
            ["intent_types"] = intentTypes,
            ["intents"] = intents
        };
        if (isConditionalAlt)
            entry["conditional"] = true;
        return entry;
    }

    private static Dictionary<string, object?>? BuildEnemyNextTurnForecast(Creature creature)
    {
        try
        {
            var monster = creature.Monster;
            var machine = monster?.MoveStateMachine;
            var curMove = monster?.NextMove;
            if (monster == null || machine == null || curMove == null)
                return null;

            var targets = creature.CombatState?.PlayerCreatures;
            var stateLog = machine.StateLog;

            var moveHistory = new List<string>();
            if (stateLog != null)
            {
                foreach (var s in stateLog)
                {
                    if (s.IsMove && !string.IsNullOrEmpty(s.Id))
                        moveHistory.Add(s.Id);
                }
                if (moveHistory.Count > 8)
                    moveHistory = moveHistory.Skip(moveHistory.Count - 8).ToList();
            }

            string? nextStateId = curMove.FollowUpState?.Id ?? curMove.FollowUpStateId;
            if (string.IsNullOrEmpty(nextStateId) || !machine.States.TryGetValue(nextStateId, out var startState))
                return null;

            var activeMoves = new Dictionary<string, Dictionary<string, object?>>(StringComparer.Ordinal);
            var condAlts = new Dictionary<string, Dictionary<string, object?>>(StringComparer.Ordinal);
            bool hasConditionalBranch = false;

            void ExpandState(MonsterState stateNode, double pathProb, bool isAlt, HashSet<string> pathVisited, int depth)
            {
                if (depth > 8 || stateNode == null)
                    return;
                string nodeKey = stateNode.Id ?? "";
                if (!string.IsNullOrEmpty(nodeKey) && !pathVisited.Add(nodeKey))
                    return;

                try
                {
                    if (stateNode is MoveState ms)
                    {
                        string moveId = ms.StateId ?? ms.Id ?? "UNKNOWN_MOVE";
                        var targetDict = isAlt ? condAlts : activeMoves;
                        if (targetDict.TryGetValue(moveId, out var existing))
                        {
                            if (!isAlt)
                            {
                                double prevProb = existing.TryGetValue("prob", out var pObj) && pObj is double d ? d : 0.0;
                                existing["prob"] = Math.Round(prevProb + pathProb, 4);
                            }
                        }
                        else
                        {
                            targetDict[moveId] = BuildForecastMoveEntry(ms, creature, targets, isAlt ? 0.0 : pathProb, isAlt);
                        }
                    }
                    else if (stateNode is RandomBranchState rbs)
                    {
                        var candidates = new List<(MonsterState Target, float Weight)>();
                        float totalW = 0f;
                        IReadOnlyList<MonsterState> safeLog = (IReadOnlyList<MonsterState>?)stateLog ?? Array.Empty<MonsterState>();
                        foreach (var sw in rbs.States)
                        {
                            float w = ComputeRandomBranchWeight(sw, machine, safeLog);
                            if (w > 0f && machine.States.TryGetValue(sw.stateId, out var tgt))
                            {
                                candidates.Add((tgt, w));
                                totalW += w;
                            }
                        }
                        if (totalW > 0f)
                        {
                            foreach (var (tgt, w) in candidates)
                            {
                                ExpandState(tgt, pathProb * (w / totalW), isAlt, new HashSet<string>(pathVisited, StringComparer.Ordinal), depth + 1);
                            }
                        }
                    }
                    else if (stateNode is ConditionalBranchState cbs)
                    {
                        hasConditionalBranch = true;
                        string? chosenId = null;
                        var allBranchIds = new List<string>();
                        var branches = GetConditionalBranches(cbs);
                        if (branches != null)
                        {
                            foreach (var brObj in branches)
                            {
                                if (brObj == null) continue;
                                var (brId, score) = EvaluateConditionalBranch(brObj);
                                if (string.IsNullOrEmpty(brId))
                                    continue;
                                if (!allBranchIds.Contains(brId, StringComparer.Ordinal))
                                    allBranchIds.Add(brId);
                                if (chosenId == null && score > 0f)
                                    chosenId = brId;
                            }
                        }
                        if (chosenId == null && allBranchIds.Count > 0)
                            chosenId = allBranchIds[0];

                        foreach (var brId in allBranchIds)
                        {
                            if (!machine.States.TryGetValue(brId, out var tgt))
                                continue;
                            bool branchIsAlt = isAlt || !string.Equals(brId, chosenId, StringComparison.Ordinal);
                            double branchProb = branchIsAlt ? 0.0 : pathProb;
                            ExpandState(tgt, branchProb, branchIsAlt, new HashSet<string>(pathVisited, StringComparer.Ordinal), depth + 1);
                        }
                    }
                }
                finally
                {
                    if (!string.IsNullOrEmpty(nodeKey))
                        pathVisited.Remove(nodeKey);
                }
            }

            ExpandState(startState, 1.0, false, new HashSet<string>(StringComparer.Ordinal), 0);

            if (activeMoves.Count == 0 && condAlts.Count == 0)
                return null;

            var moveList = activeMoves.Values
                .OrderByDescending(m => m["prob"] is double d ? d : 0.0)
                .ThenByDescending(m => m["total_damage"] is int dmg ? dmg : 0)
                .ToList();

            double sumP = moveList.Sum(m => m["prob"] is double d ? d : 0.0);
            if (sumP > 0.0 && Math.Abs(sumP - 1.0) > 1e-4)
            {
                foreach (var m in moveList)
                {
                    double p = m["prob"] is double d ? d : 0.0;
                    m["prob"] = Math.Round(p / sumP, 4);
                }
            }

            double expectedDmg = 0.0;
            double attackProb = 0.0;
            int maxDmg = 0;
            int minDmg = moveList.Count > 0 ? int.MaxValue : 0;

            foreach (var m in moveList)
            {
                double p = m["prob"] is double d ? d : 0.0;
                int td = m["total_damage"] is int dmg ? dmg : 0;
                bool hasAtk = m["intent_types"] is List<string> its && its.Any(t =>
                    t.IndexOf("Attack", StringComparison.OrdinalIgnoreCase) >= 0 ||
                    t.IndexOf("DeathBlow", StringComparison.OrdinalIgnoreCase) >= 0);

                expectedDmg += p * td;
                if (hasAtk || td > 0)
                    attackProb += p;
                if (td > maxDmg)
                    maxDmg = td;
                if (td < minDmg)
                    minDmg = td;
            }
            if (minDmg == int.MaxValue)
                minDmg = 0;

            var altList = condAlts.Values
                .Where(a => !activeMoves.ContainsKey(a["move_id"] as string ?? ""))
                .ToList();

            var forecast = new Dictionary<string, object?>
            {
                ["current_move_id"] = curMove.StateId ?? curMove.Id,
                ["move_history"] = moveHistory,
                ["expected_damage"] = Math.Round(expectedDmg, 1),
                ["max_damage"] = maxDmg,
                ["min_damage"] = minDmg,
                ["attack_prob"] = Math.Round(Math.Clamp(attackProb, 0.0, 1.0), 3),
                ["has_conditional_branch"] = hasConditionalBranch,
                ["moves"] = moveList
            };
            if (altList.Count > 0)
                forecast["conditional_alternatives"] = altList;
            return forecast;
        }
        catch
        {
            return null;
        }
    }

    private static List<Dictionary<string, object?>> SerializeEncounterPool(IEnumerable<EncounterModel> encounters)
    {
        var list = new List<Dictionary<string, object?>>();
        var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (var enc in encounters)
        {
            if (enc == null) continue;
            string encId = enc.Id?.Entry ?? "";
            if (string.IsNullOrEmpty(encId) || !seen.Add(encId))
                continue;

            var tags = new List<string>();
            try
            {
                foreach (var t in enc.Tags)
                {
                    if (t != EncounterTag.None)
                        tags.Add(t.ToString());
                }
            }
            catch { }

            var monsters = new List<string>();
            try
            {
                foreach (var m in enc.AllPossibleMonsters)
                {
                    string mid = m?.Id?.Entry ?? "";
                    if (!string.IsNullOrEmpty(mid) && !monsters.Contains(mid, StringComparer.OrdinalIgnoreCase))
                        monsters.Add(mid);
                }
            }
            catch { }

            list.Add(new Dictionary<string, object?>
            {
                ["id"] = encId,
                ["tags"] = tags,
                ["monsters"] = monsters
            });
        }
        return list;
    }

    private static Dictionary<string, object?>? BuildActEncounterModel(RunState runState)
    {
        try
        {
            var act = runState.Act;
            if (act == null)
                return null;

            string actId = act.Id?.Entry ?? "";
            if (string.IsNullOrEmpty(actId))
                return null;

            Dictionary<string, object?> staticPools;
            lock (_actPoolCacheLock)
            {
                if (!_actPoolStaticCache.TryGetValue(actId, out staticPools!))
                {
                    staticPools = new Dictionary<string, object?>
                    {
                        ["weak"] = SerializeEncounterPool(act.AllWeakEncounters),
                        ["regular"] = SerializeEncounterPool(act.AllRegularEncounters),
                        ["elite"] = SerializeEncounterPool(act.AllEliteEncounters),
                        ["boss"] = SerializeEncounterPool(act.AllBossEncounters)
                    };
                    _actPoolStaticCache[actId] = staticPools;
                }
            }

            int weakCount = runState.GameMode == GameMode.Blitz ? 1 : GetActWeakEncounterCount(act, actId);

            // Read ONLY already-visited rooms from MapPointHistory (never read ActModel._rooms!)
            var normalHist = new List<string>();
            var eliteHist = new List<string>();
            var bossHist = new List<string>();

            var mapHistory = runState.MapPointHistory;
            int actIdx = runState.CurrentActIndex;
            if (mapHistory != null && actIdx >= 0 && actIdx < mapHistory.Count)
            {
                var actEntries = mapHistory[actIdx];
                if (actEntries != null)
                {
                    foreach (var entry in actEntries)
                    {
                        if (entry?.Rooms == null) continue;
                        foreach (var room in entry.Rooms)
                        {
                            string? encId = room?.ModelId?.Entry;
                            if (string.IsNullOrEmpty(encId))
                                continue;
                            if (room!.RoomType == RoomType.Monster)
                                normalHist.Add(encId);
                            else if (room.RoomType == RoomType.Elite)
                                eliteHist.Add(encId);
                            else if (room.RoomType == RoomType.Boss)
                                bossHist.Add(encId);
                        }
                    }
                }
            }

            return new Dictionary<string, object?>
            {
                ["act_id"] = actId,
                ["act_title"] = SafeGetText(() => act.Title) ?? actId,
                ["number_of_weak_encounters"] = weakCount,
                ["pools"] = staticPools,
                ["history"] = new Dictionary<string, object?>
                {
                    ["normal_encounters"] = normalHist,
                    ["elite_encounters"] = eliteHist,
                    ["boss_encounters"] = bossHist
                }
            };
        }
        catch
        {
            return null;
        }
    }
}
