#!/usr/bin/env python3
"""
Bannerlord Targeted Fast API Doc Grabber - fixed member-query build.

What this version fixes:
- Accepts both type queries and member queries:
    CharacterObject
    CharacterObject.TroopWage
    MBObjectManager.RegisterObject<T>
    TroopRoster.AddToCounts
    Equipment.Clone
- Member queries resolve the parent type page, then filter the requested member.
- Dotted member names no longer accidentally resolve to unrelated short-name pages.
  Example: CharacterObject.Culture now resolves CharacterObject and filters Culture,
  instead of resolving a random Culture namespace.
- Pasted markdown/prose lines are ignored instead of becoming fake API queries.
- Keeps the fast 4-index-page cache approach.
- Resolves alias-expanded candidates before fallback resolution.
- Allows Parent.Member filtering from namespace pages so enum queries like WeaponClass work.
- Filters namespace enums as first-class API results instead of warning as unresolved members.

Install:
    pip install requests beautifulsoup4

Examples:
    python main.py --version 1.2.10 --input api_queries.txt --out api_dump.md --workers 24 --verbose
    python main.py --version 1.2.10 --input api_queries.txt --out api_dump.json --format json --workers 24

Useful flags:
    --refresh-index   Rebuild the lightweight index cache.
    --refresh-pages   Redownload cached API pages.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import html
import json
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import urljoin, urlparse, urldefrag

try:
    import requests
except ImportError as exc:
    raise SystemExit("Missing dependency: requests. Install with: pip install requests beautifulsoup4") from exc

try:
    from bs4 import BeautifulSoup, Tag
except ImportError as exc:
    raise SystemExit("Missing dependency: beautifulsoup4. Install with: pip install requests beautifulsoup4") from exc


SCRIPT_ID = "bannerlord-targeted-fast-fixed-v3"
SCRIPT_BUILD = "2026-06-02"
DEFAULT_BASE_URL = "https://apidoc.bannerlord.com/v/{version}/"
USER_AGENT = "Mozilla/5.0 BannerlordTargetedFastApiDocGrabber/2.0"

INDEX_PAGES = ("annotated.html", "classes.html", "hierarchy.html", "namespaces.html")
PAGE_PREFIXES = ("class_", "struct_", "interface_", "namespace_")

ALIASES: Dict[str, List[str]] = {
    # ---------------------------------------------------------------------
    # Screen / UI aliases
    # ---------------------------------------------------------------------
    "ScreenBase": ["TaleWorlds.ScreenSystem.ScreenBase"],
    "ScreenLayer": ["TaleWorlds.ScreenSystem.ScreenLayer"],
    "ScreenManager": ["TaleWorlds.ScreenSystem.ScreenManager"],
    "GauntletLayer": ["TaleWorlds.ScreenSystem.GauntletLayer"],
    "GlobalLayer": ["TaleWorlds.ScreenSystem.GlobalLayer"],
    "ViewModelLayer": ["TaleWorlds.ScreenSystem.ViewModelLayer"],
    "IGameStateListener": ["TaleWorlds.Core.IGameStateListener"],
    "TaleWorlds.ScreenSystem.IGameStateListener": ["TaleWorlds.Core.IGameStateListener"],
    "MissionScreen": ["TaleWorlds.MountAndBlade.View.Screen.MissionScreen"],
    "MapScreen": ["TaleWorlds.MountAndBlade.View.Screen.MapScreen"],
    "MissionView": ["TaleWorlds.MountAndBlade.View.MissionViews.MissionView"],

    # ---------------------------------------------------------------------
    # Text / localization aliases
    # ---------------------------------------------------------------------
    "TextObject": ["TaleWorlds.Localization.TextObject", "TaleWorlds.Core.TextObject"],
    "TaleWorlds.Core.TextObject": ["TaleWorlds.Localization.TextObject"],
    "GameTexts": ["TaleWorlds.Localization.GameTexts", "TaleWorlds.Core.GameTexts"],
    "MBTextManager": ["TaleWorlds.Localization.MBTextManager"],
    "LocalizationManager": ["TaleWorlds.Localization.LocalizationManager"],

    # ---------------------------------------------------------------------
    # Object system aliases
    # ---------------------------------------------------------------------
    "MBObjectManager": ["TaleWorlds.ObjectSystem.MBObjectManager"],
    "ObjectManager": ["TaleWorlds.ObjectSystem.MBObjectManager"],
    "MBObjectBase": ["TaleWorlds.ObjectSystem.MBObjectBase", "TaleWorlds.Core.MBObjectBase"],
    "ObjectBase": ["TaleWorlds.ObjectSystem.MBObjectBase", "TaleWorlds.Core.MBObjectBase"],

    # ---------------------------------------------------------------------
    # Core / common object aliases
    # ---------------------------------------------------------------------
    "ActionSetCode": ["TaleWorlds.Core.ActionSetCode"],
    "ActionIndexCache": ["TaleWorlds.MountAndBlade.ActionIndexCache", "TaleWorlds.Core.ActionIndexCache"],
    "TaleWorlds.Core.ActionIndexCache": ["TaleWorlds.MountAndBlade.ActionIndexCache"],
    "ActionIndexValueCache": ["TaleWorlds.MountAndBlade.ActionIndexValueCache"],
    "AgentData": ["TaleWorlds.Core.AgentData"],
    "BasicCharacterObject": ["TaleWorlds.Core.BasicCharacterObject"],
    "BasicCultureObject": ["TaleWorlds.Core.BasicCultureObject"],
    "BodyProperties": ["TaleWorlds.Core.BodyProperties"],
    "BodyPropertiesSeed": ["TaleWorlds.Core.BodyPropertiesSeed"],
    "CharacterSkills": ["TaleWorlds.Core.CharacterSkills"],
    "SkillObject": ["TaleWorlds.Core.SkillObject"],
    "Monster": ["TaleWorlds.Core.Monster"],
    "Game": ["TaleWorlds.Core.Game"],
    "GameType": ["TaleWorlds.Core.GameType"],
    "GameModels": ["TaleWorlds.Core.GameModels"],
    "GameModel": ["TaleWorlds.Core.GameModel"],
    "GameManagerBase": ["TaleWorlds.Core.GameManagerBase"],
    "IAgentOriginBase": ["TaleWorlds.Core.IAgentOriginBase"],
    "IBattleCombatant": ["TaleWorlds.Core.IBattleCombatant"],
    "IFormationUnit": ["TaleWorlds.Core.IFormationUnit"],
    "IMission": ["TaleWorlds.Core.IMission"],
    "ICommunicator": ["TaleWorlds.Core.ICommunicator"],
    "VirtualPlayer": ["TaleWorlds.Core.VirtualPlayer"],

    # ---------------------------------------------------------------------
    # Core enum aliases that often get queried under the wrong namespace.
    # Namespace-parent filtering now extracts these from TaleWorlds.Core.
    # ---------------------------------------------------------------------
    "AgentFlag": ["TaleWorlds.Core.AgentFlag"],
    "AgentState": ["TaleWorlds.Core.AgentState"],
    "AgentAttackType": ["TaleWorlds.Core.AgentAttackType"],
    "BattleSideEnum": ["TaleWorlds.Core.BattleSideEnum"],
    "BattleState": ["TaleWorlds.Core.BattleState"],
    "CultureCode": ["TaleWorlds.Core.CultureCode"],
    "DamageTypes": ["TaleWorlds.Core.DamageTypes"],
    "DrivenProperty": ["TaleWorlds.Core.DrivenProperty"],
    "EquipmentFlags": ["TaleWorlds.Core.EquipmentFlags"],
    "EquipmentIndex": ["TaleWorlds.Core.EquipmentIndex"],
    "FormationClass": ["TaleWorlds.Core.FormationClass"],
    "MissionMode": ["TaleWorlds.Core.MissionMode"],
    "TaleWorlds.MountAndBlade.MissionMode": ["TaleWorlds.Core.MissionMode"],
    "StrikeType": ["TaleWorlds.Core.StrikeType"],
    "TroopType": ["TaleWorlds.Core.TroopType"],
    "TroopUsageFlags": ["TaleWorlds.Core.TroopUsageFlags"],
    "WeaponClass": ["TaleWorlds.Core.WeaponClass"],
    "WeaponFlags": ["TaleWorlds.Core.WeaponFlags"],
    "ManagedParametersEnum": ["TaleWorlds.Core.ManagedParametersEnum", "TaleWorlds.MountAndBlade.ManagedParametersEnum"],
    "TaleWorlds.MountAndBlade.ManagedParametersEnum": ["TaleWorlds.Core.ManagedParametersEnum"],

    # ---------------------------------------------------------------------
    # Equipment / item / weapon aliases
    # ---------------------------------------------------------------------
    "Equipment": ["TaleWorlds.Core.Equipment"],
    "EquipmentElement": ["TaleWorlds.Core.EquipmentElement"],
    "EquipmentRoster": ["TaleWorlds.Core.MBEquipmentRoster"],
    "MBEquipmentRoster": ["TaleWorlds.Core.MBEquipmentRoster"],
    "ItemObject": ["TaleWorlds.Core.ItemObject"],
    "ItemComponent": ["TaleWorlds.Core.ItemComponent"],
    "ItemCategory": ["TaleWorlds.Core.ItemCategory"],
    "ItemModifier": ["TaleWorlds.Core.ItemModifier"],
    "ItemModifierGroup": ["TaleWorlds.Core.ItemModifierGroup"],
    "ItemRosterElement": ["TaleWorlds.Core.ItemRosterElement"],
    "WeaponComponent": ["TaleWorlds.Core.WeaponComponent"],
    "WeaponComponentData": ["TaleWorlds.Core.WeaponComponentData"],
    "WeaponUsageData": ["TaleWorlds.Core.WeaponUsageData"],
    "WeaponDesign": ["TaleWorlds.Core.WeaponDesign"],
    "WeaponDesignElement": ["TaleWorlds.Core.WeaponDesignElement"],
    "WeaponDescription": ["TaleWorlds.Core.WeaponDescription"],

    # ---------------------------------------------------------------------
    # Library aliases
    # ---------------------------------------------------------------------
    "Vec2": ["TaleWorlds.Library.Vec2"],
    "Vec3": ["TaleWorlds.Library.Vec3"],
    "Mat3": ["TaleWorlds.Library.Mat3"],
    "MatrixFrame": ["TaleWorlds.Library.MatrixFrame"],
    "Color": ["TaleWorlds.Library.Color"],
    "Colors": ["TaleWorlds.Library.Colors"],
    "InformationManager": ["TaleWorlds.Library.InformationManager", "TaleWorlds.Core.MBInformationManager"],
    "InformationMessage": ["TaleWorlds.Library.InformationMessage"],
    "MBMath": ["TaleWorlds.Library.MBMath"],
    "MBRandom": ["TaleWorlds.Core.MBRandom", "TaleWorlds.Library.MBRandom"],
    "MBCommon": ["TaleWorlds.Library.MBCommon"],
    "ViewModel": ["TaleWorlds.Library.ViewModel"],
    "Timer": ["TaleWorlds.Core.Timer", "TaleWorlds.Library.Timer"],

    # ---------------------------------------------------------------------
    # Engine / scene aliases
    # ---------------------------------------------------------------------
    "GameEntity": ["TaleWorlds.Engine.GameEntity"],
    "Scene": ["TaleWorlds.Engine.Scene"],
    "MetaMesh": ["TaleWorlds.Engine.MetaMesh"],
    "Mesh": ["TaleWorlds.Engine.Mesh"],
    "Material": ["TaleWorlds.Engine.Material"],
    "Texture": ["TaleWorlds.Engine.Texture"],
    "ParticleSystem": ["TaleWorlds.Engine.ParticleSystem"],
    "Light": ["TaleWorlds.Engine.Light"],
    "SoundEvent": ["TaleWorlds.Engine.SoundEvent"],
    "ManagedScriptComponent": ["TaleWorlds.Engine.ManagedScriptComponent"],
    "ScriptComponentBehavior": ["TaleWorlds.Engine.ScriptComponentBehavior", "TaleWorlds.Library.ScriptComponentBehavior"],
    "ResourceDepot": ["TaleWorlds.Engine.ResourceDepot"],
    "MBDebug": ["TaleWorlds.Engine.MBDebug", "TaleWorlds.Library.Debug"],

    # ---------------------------------------------------------------------
    # MountAndBlade agent / visuals / animation aliases
    # ---------------------------------------------------------------------
    "Agent": ["TaleWorlds.MountAndBlade.Agent"],
    "MBAgent": ["TaleWorlds.MountAndBlade.Agent"],
    "AgentComponent": ["TaleWorlds.MountAndBlade.AgentComponent"],
    "HumanAIComponent": ["TaleWorlds.MountAndBlade.HumanAIComponent"],
    "AgentNavigator": ["TaleWorlds.MountAndBlade.AgentNavigator"],
    "AgentAIStateFlag": ["TaleWorlds.MountAndBlade.AgentAIStateFlag", "TaleWorlds.MountAndBlade.Agent.AIStateFlag"],
    "AgentMovementLockedState": ["TaleWorlds.MountAndBlade.AgentMovementLockedState"],
    "AgentGuardMode": ["TaleWorlds.MountAndBlade.AgentGuardMode"],
    "AgentDrivenProperties": ["TaleWorlds.MountAndBlade.AgentDrivenProperties"],
    "AgentBuildData": ["TaleWorlds.MountAndBlade.AgentBuildData"],
    "BasicBattleAgentOrigin": ["TaleWorlds.MountAndBlade.BasicBattleAgentOrigin"],
    "AgentVisuals": [
        "TaleWorlds.MountAndBlade.MBAgentVisuals",
        "TaleWorlds.MountAndBlade.AgentVisualsData",
        "TaleWorlds.MountAndBlade.AgentVisualHolder",
    ],
    "TaleWorlds.MountAndBlade.AgentVisuals": [
        "TaleWorlds.MountAndBlade.MBAgentVisuals",
        "TaleWorlds.MountAndBlade.AgentVisualsData",
        "TaleWorlds.MountAndBlade.AgentVisualHolder",
    ],
    "MBAgentVisuals": ["TaleWorlds.MountAndBlade.MBAgentVisuals"],
    "AgentVisualsData": ["TaleWorlds.MountAndBlade.AgentVisualsData"],
    "AgentVisualHolder": ["TaleWorlds.MountAndBlade.AgentVisualHolder"],
    "AnimationSystemData": ["TaleWorlds.MountAndBlade.AnimationSystemData"],

    # ---------------------------------------------------------------------
    # MountAndBlade mission aliases
    # ---------------------------------------------------------------------
    "Mission": ["TaleWorlds.MountAndBlade.Mission"],
    "MissionBehavior": ["TaleWorlds.MountAndBlade.MissionBehavior"],
    "MissionLogic": ["TaleWorlds.MountAndBlade.MissionLogic"],
    "MissionState": ["TaleWorlds.MountAndBlade.MissionState"],
    "MissionAgentSpawnLogic": ["TaleWorlds.MountAndBlade.MissionAgentSpawnLogic"],
    "MissionAgentHandler": ["TaleWorlds.MountAndBlade.MissionAgentHandler"],
    "MissionCombatantsLogic": ["TaleWorlds.MountAndBlade.MissionCombatantsLogic"],
    "MissionAIComponent": ["TaleWorlds.MountAndBlade.MissionAIComponent"],
    "MissionLobbyComponent": ["TaleWorlds.MountAndBlade.MissionLobbyComponent"],
    "MissionFacialAnimationHandler": ["TaleWorlds.MountAndBlade.MissionFacialAnimationHandler"],
    "MissionRecorder": ["TaleWorlds.MountAndBlade.MissionRecorder"],
    "MissionObject": ["TaleWorlds.MountAndBlade.MissionObject"],
    "SynchedMissionObject": ["TaleWorlds.MountAndBlade.SynchedMissionObject"],

    # ---------------------------------------------------------------------
    # MountAndBlade combat aliases
    # ---------------------------------------------------------------------
    "Blow": ["TaleWorlds.MountAndBlade.Blow"],
    "AttackCollisionData": ["TaleWorlds.MountAndBlade.AttackCollisionData"],
    "MissionWeapon": ["TaleWorlds.MountAndBlade.MissionWeapon"],
    "WeaponInfo": ["TaleWorlds.MountAndBlade.WeaponInfo"],
    "WeaponStatsData": ["TaleWorlds.MountAndBlade.WeaponStatsData"],
    "AgentApplyDamageModel": ["TaleWorlds.MountAndBlade.AgentApplyDamageModel"],
    "DamageParticleModel": ["TaleWorlds.MountAndBlade.DamageParticleModel"],

    # ---------------------------------------------------------------------
    # Team / formation / order aliases
    # ---------------------------------------------------------------------
    "Team": ["TaleWorlds.MountAndBlade.Team"],
    "MBTeam": ["TaleWorlds.MountAndBlade.MBTeam"],
    "TeamAIComponent": ["TaleWorlds.MountAndBlade.TeamAIComponent"],
    "Formation": ["TaleWorlds.MountAndBlade.Formation"],
    "MovementOrder": ["TaleWorlds.MountAndBlade.MovementOrder"],
    "ArrangementOrder": ["TaleWorlds.MountAndBlade.ArrangementOrder"],
    "FacingOrder": ["TaleWorlds.MountAndBlade.FacingOrder"],
    "FormOrder": ["TaleWorlds.MountAndBlade.FormOrder"],
    "OrderController": ["TaleWorlds.MountAndBlade.OrderController"],

    # ---------------------------------------------------------------------
    # Usable mission object aliases
    # ---------------------------------------------------------------------
    "UsableMissionObject": ["TaleWorlds.MountAndBlade.UsableMissionObject"],
    "UsableMachine": ["TaleWorlds.MountAndBlade.UsableMachine"],
    "UsableMachineAIBase": ["TaleWorlds.MountAndBlade.UsableMachineAIBase"],
    "StandingPoint": ["TaleWorlds.MountAndBlade.StandingPoint"],
    "StandingPointWithTeamLimit": ["TaleWorlds.MountAndBlade.StandingPointWithTeamLimit"],
    "SpawnPoint": ["TaleWorlds.MountAndBlade.SpawnPoint"],
    "Passage": ["TaleWorlds.MountAndBlade.Passage"],
    "Chair": ["TaleWorlds.MountAndBlade.Chair", "SandBox.Objects.Usables.Chair"],
    "GameEntityWithWorldPosition": ["TaleWorlds.MountAndBlade.GameEntityWithWorldPosition"],

    # ---------------------------------------------------------------------
    # Campaign basics
    # ---------------------------------------------------------------------
    "Campaign": ["TaleWorlds.CampaignSystem.Campaign"],
    "CampaignGameStarter": ["TaleWorlds.CampaignSystem.CampaignGameStarter"],
    "CampaignBehaviorBase": ["TaleWorlds.CampaignSystem.CampaignBehaviorBase"],
    "ICampaignBehavior": ["TaleWorlds.CampaignSystem.ICampaignBehavior"],
    "CampaignTime": ["TaleWorlds.CampaignSystem.CampaignTime"],
    "CampaignEvents": ["TaleWorlds.CampaignSystem.CampaignEvents"],
    "CampaignMission": ["TaleWorlds.CampaignSystem.CampaignMission"],
    "CampaignMissionComponent": ["SandBox.Missions.MissionLogics.CampaignMissionComponent"],
    "CampaignAgentComponent": ["SandBox.Missions.MissionLogics.CampaignAgentComponent"],

    # ---------------------------------------------------------------------
    # Campaign character / hero aliases
    # ---------------------------------------------------------------------
    "CharacterObject": ["TaleWorlds.CampaignSystem.CharacterObject"],
    "Hero": ["TaleWorlds.CampaignSystem.Hero"],
    "HeroDeveloper": ["TaleWorlds.CampaignSystem.HeroDeveloper"],
    "HeroCreator": ["TaleWorlds.CampaignSystem.HeroCreator"],
    "CharacterRelationManager": ["TaleWorlds.CampaignSystem.CharacterRelationManager"],
    "Occupation": ["TaleWorlds.CampaignSystem.Occupation", "TaleWorlds.CampaignSystem.CharacterObject.Occupation"],

    # ---------------------------------------------------------------------
    # Campaign party / roster aliases
    # ---------------------------------------------------------------------
    "MobileParty": ["TaleWorlds.CampaignSystem.MobileParty"],
    "PartyBase": ["TaleWorlds.CampaignSystem.PartyBase"],
    "TroopRoster": ["TaleWorlds.CampaignSystem.Roster.TroopRoster"],
    "TroopRosterElement": ["TaleWorlds.CampaignSystem.Roster.TroopRosterElement"],
    "PartyComponent": ["TaleWorlds.CampaignSystem.Party.PartyComponents.PartyComponent"],
    "BanditPartyComponent": ["TaleWorlds.CampaignSystem.Party.PartyComponents.BanditPartyComponent"],
    "CaravanPartyComponent": ["TaleWorlds.CampaignSystem.Party.PartyComponents.CaravanPartyComponent"],
    "CustomPartyComponent": ["TaleWorlds.CampaignSystem.Party.PartyComponents.CustomPartyComponent"],
    "LordPartyComponent": ["TaleWorlds.CampaignSystem.Party.PartyComponents.LordPartyComponent"],
    "MilitiaPartyComponent": ["TaleWorlds.CampaignSystem.Party.PartyComponents.MilitiaPartyComponent"],
    "VillagerPartyComponent": ["TaleWorlds.CampaignSystem.Party.PartyComponents.VillagerPartyComponent"],
    "MobilePartyAi": ["TaleWorlds.CampaignSystem.Party.MobilePartyAi"],

    # ---------------------------------------------------------------------
    # Campaign settlement / location aliases.
    # Try both Settlements and Settlements.Locations because generated
    # namespaces vary across docs/builds.
    # ---------------------------------------------------------------------
    "Settlement": ["TaleWorlds.CampaignSystem.Settlements.Settlement"],
    "Town": ["TaleWorlds.CampaignSystem.Settlements.Town"],
    "Village": ["TaleWorlds.CampaignSystem.Settlements.Village"],
    "Alley": ["TaleWorlds.CampaignSystem.Settlements.Alley"],
    "Location": ["TaleWorlds.CampaignSystem.Settlements.Location", "TaleWorlds.CampaignSystem.Settlements.Locations.Location"],
    "LocationComplex": ["TaleWorlds.CampaignSystem.Settlements.LocationComplex", "TaleWorlds.CampaignSystem.Settlements.Locations.LocationComplex"],
    "LocationCharacter": ["TaleWorlds.CampaignSystem.Settlements.LocationCharacter", "TaleWorlds.CampaignSystem.Settlements.Locations.LocationCharacter"],
    "LocationEncounter": ["TaleWorlds.CampaignSystem.Settlements.LocationEncounter", "TaleWorlds.CampaignSystem.Settlements.Locations.LocationEncounter"],
    "LocationModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.LocationModel"],
    "SettlementComponent": ["TaleWorlds.CampaignSystem.Settlements.SettlementComponent"],

    # Fully-qualified location aliases for wrong namespace corrections.
    "TaleWorlds.CampaignSystem.Settlements.Location": [
        "TaleWorlds.CampaignSystem.Settlements.Location",
        "TaleWorlds.CampaignSystem.Settlements.Locations.Location",
    ],
    "TaleWorlds.CampaignSystem.Settlements.LocationComplex": [
        "TaleWorlds.CampaignSystem.Settlements.LocationComplex",
        "TaleWorlds.CampaignSystem.Settlements.Locations.LocationComplex",
    ],
    "TaleWorlds.CampaignSystem.Settlements.LocationCharacter": [
        "TaleWorlds.CampaignSystem.Settlements.LocationCharacter",
        "TaleWorlds.CampaignSystem.Settlements.Locations.LocationCharacter",
    ],
    "TaleWorlds.CampaignSystem.Settlements.LocationEncounter": [
        "TaleWorlds.CampaignSystem.Settlements.LocationEncounter",
        "TaleWorlds.CampaignSystem.Settlements.Locations.LocationEncounter",
    ],

    # ---------------------------------------------------------------------
    # Clan / kingdom / faction aliases
    # ---------------------------------------------------------------------
    "Clan": ["TaleWorlds.CampaignSystem.Clan"],
    "Kingdom": ["TaleWorlds.CampaignSystem.Kingdom"],
    "MapFaction": ["TaleWorlds.CampaignSystem.MapFaction"],
    "IFaction": ["TaleWorlds.CampaignSystem.IFaction"],
    "FactionManager": ["TaleWorlds.CampaignSystem.FactionManager"],

    # ---------------------------------------------------------------------
    # Map event / encounter aliases
    # ---------------------------------------------------------------------
    "MapEvent": ["TaleWorlds.CampaignSystem.MapEvent", "TaleWorlds.CampaignSystem.MapEvents.MapEvent"],
    "MapEventSide": ["TaleWorlds.CampaignSystem.MapEventSide", "TaleWorlds.CampaignSystem.MapEvents.MapEventSide"],
    "MapEventParty": ["TaleWorlds.CampaignSystem.MapEventParty", "TaleWorlds.CampaignSystem.MapEvents.MapEventParty"],
    "MapEventComponent": ["TaleWorlds.CampaignSystem.MapEvents.MapEventComponent"],
    "PlayerEncounter": ["TaleWorlds.CampaignSystem.Encounters.PlayerEncounter"],

    # ---------------------------------------------------------------------
    # Campaign actions aliases
    # ---------------------------------------------------------------------
    "ChangeClanInfluenceAction": ["TaleWorlds.CampaignSystem.Actions.ChangeClanInfluenceAction"],
    "ChangeClanRenownAction": ["TaleWorlds.CampaignSystem.Actions.ChangeClanRenownAction"],
    "ChangeHeroGoldAction": ["TaleWorlds.CampaignSystem.Actions.ChangeHeroGoldAction"],
    "ChangeRelationAction": ["TaleWorlds.CampaignSystem.Actions.ChangeRelationAction"],
    "DeclareWarAction": ["TaleWorlds.CampaignSystem.Actions.DeclareWarAction"],
    "DestroyPartyAction": ["TaleWorlds.CampaignSystem.Actions.DestroyPartyAction"],
    "GiveGoldAction": ["TaleWorlds.CampaignSystem.Actions.GiveGoldAction"],
    "GiveItemAction": ["TaleWorlds.CampaignSystem.Actions.GiveItemAction"],
    "GiveTroopsAction": ["TaleWorlds.CampaignSystem.Actions.GiveTroopsAction"],
    "KillCharacterAction": ["TaleWorlds.CampaignSystem.Actions.KillCharacterAction"],
    "MakePeaceAction": ["TaleWorlds.CampaignSystem.Actions.MakePeaceAction"],
    "TakePrisonerAction": ["TaleWorlds.CampaignSystem.Actions.TakePrisonerAction"],
    "EndCaptivityAction": ["TaleWorlds.CampaignSystem.Actions.EndCaptivityAction"],
    "ChangeOwnerOfSettlementAction": ["TaleWorlds.CampaignSystem.Actions.ChangeOwnerOfSettlementAction"],
    "StartBattleAction": ["TaleWorlds.CampaignSystem.Actions.StartBattleAction"],
    "EnterSettlementAction": ["TaleWorlds.CampaignSystem.Actions.EnterSettlementAction"],
    "LeaveSettlementAction": ["TaleWorlds.CampaignSystem.Actions.LeaveSettlementAction"],

    # ---------------------------------------------------------------------
    # Game menu aliases
    # ---------------------------------------------------------------------
    "GameMenu": ["TaleWorlds.CampaignSystem.GameMenus.GameMenu"],
    "GameMenuOption": ["TaleWorlds.CampaignSystem.GameMenus.GameMenuOption"],
    "MenuCallbackArgs": ["TaleWorlds.CampaignSystem.GameMenus.MenuCallbackArgs"],
    "MenuContext": ["TaleWorlds.CampaignSystem.GameMenus.MenuContext"],
    "GameMenuManager": ["TaleWorlds.CampaignSystem.GameMenus.GameMenuManager"],

    # ---------------------------------------------------------------------
    # Conversation aliases
    # ---------------------------------------------------------------------
    "CampaignDialogFlow": ["TaleWorlds.CampaignSystem.Conversation.CampaignDialogFlow"],
    "ConversationSentence": ["TaleWorlds.CampaignSystem.Conversation.ConversationSentence"],
    "ConversationManager": ["TaleWorlds.CampaignSystem.Conversation.ConversationManager"],
    "ConversationAgent": ["TaleWorlds.CampaignSystem.Conversation.ConversationAgent"],
    "MissionConversation": ["TaleWorlds.CampaignSystem.Conversation.MissionConversation"],

    # ---------------------------------------------------------------------
    # Quest / issue aliases
    # ---------------------------------------------------------------------
    "QuestBase": ["TaleWorlds.CampaignSystem.QuestBase"],
    "IssueBase": ["TaleWorlds.CampaignSystem.IssueBase"],
    "JournalLog": ["TaleWorlds.CampaignSystem.JournalLog"],

    # ---------------------------------------------------------------------
    # Campaign model aliases
    # ---------------------------------------------------------------------
    "PartySpeedCalculatingModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.PartySpeedCalculatingModel"],
    "PartyWageModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.PartyWageModel"],
    "PartyFoodBuyingModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.PartyFoodBuyingModel"],
    "PartyHealingModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.PartyHealingModel"],
    "PartyMoraleModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.PartyMoraleModel"],
    "PartySizeLimitModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.PartySizeLimitModel"],
    "ClanTierModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.ClanTierModel"],
    "CharacterDevelopmentModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.CharacterDevelopmentModel"],
    "CharacterStatsModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.CharacterStatsModel"],
    "CombatSimulationModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.CombatSimulationModel"],
    "ConversationModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.ConversationModel"],
    "EconomyModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.EconomyModel"],
    "EncounterModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.EncounterModel"],
    "HeroDeathProbabilityCalculationModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.HeroDeathProbabilityCalculationModel"],
    "HeroRelationModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.HeroRelationModel"],
    "ItemValueModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.ItemValueModel", "TaleWorlds.Core.ItemValueModel"],
    "MapVisibilityModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.MapVisibilityModel"],
    "PersuasionModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.PersuasionModel"],
    "PrisonerRecruitmentCalculationModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.PrisonerRecruitmentCalculationModel"],
    "RansomValueCalculationModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.RansomValueCalculationModel"],
    "RomanceModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.RomanceModel"],
    "SettlementFoodModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.SettlementFoodModel"],
    "SettlementLoyaltyModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.SettlementLoyaltyModel"],
    "SettlementMilitiaModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.SettlementMilitiaModel"],
    "SettlementSecurityModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.SettlementSecurityModel"],
    "SiegeEventModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.SiegeEventModel"],
    "SmithingModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.SmithingModel"],
    "WorkshopModel": ["TaleWorlds.CampaignSystem.ComponentInterfaces.WorkshopModel"],

    # ---------------------------------------------------------------------
    # Save system aliases
    # ---------------------------------------------------------------------
    "IDataStore": ["TaleWorlds.SaveSystem.IDataStore"],
    "SaveableClassAttribute": ["TaleWorlds.SaveSystem.SaveableClassAttribute"],
    "SaveableFieldAttribute": ["TaleWorlds.SaveSystem.SaveableFieldAttribute"],
    "SaveablePropertyAttribute": ["TaleWorlds.SaveSystem.SaveablePropertyAttribute"],
    "SaveableStructAttribute": ["TaleWorlds.SaveSystem.SaveableStructAttribute"],
    "SaveableEnumAttribute": ["TaleWorlds.SaveSystem.SaveableEnumAttribute"],
    "SaveableTypeDefiner": ["TaleWorlds.SaveSystem.SaveableTypeDefiner"],
    "LoadContext": ["TaleWorlds.SaveSystem.LoadContext"],
    "SaveContext": ["TaleWorlds.SaveSystem.SaveContext"],

    # ---------------------------------------------------------------------
    # Sandbox behavior / civilian / settlement mission aliases
    # ---------------------------------------------------------------------
    "SandBoxManager": ["SandBox.SandBoxManager"],
    "AgentBehaviorManager": ["SandBox.AgentBehaviorManager"],
    "TownCenterMissionController": [
        "SandBox.Missions.MissionLogics.TownCenterMissionController",
        "SandBox.Missions.MissionLogics.Towns.TownCenterMissionController",
    ],
    "VillageMissionController": [
        "SandBox.Missions.MissionLogics.VillageMissionController",
        "SandBox.Missions.MissionLogics.Villages.VillageMissionController",
    ],
    "CastleCourtyardMissionController": [
        "SandBox.Missions.MissionLogics.CastleCourtyardMissionController",
        "SandBox.Missions.MissionLogics.Castles.CastleCourtyardMissionController",
    ],
    "LordHallFightMissionController": [
        "SandBox.Missions.MissionLogics.LordHallFightMissionController",
        "SandBox.Missions.MissionLogics.Towns.LordHallFightMissionController",
    ],
    "AlleyFightMissionController": [
        "SandBox.Missions.MissionLogics.AlleyFightMissionController",
        "SandBox.Missions.MissionLogics.Towns.AlleyFightMissionController",
    ],
    "TavernMissionController": [
        "SandBox.Missions.MissionLogics.TavernMissionController",
        "SandBox.Missions.MissionLogics.Towns.TavernMissionController",
    ],
    "HideoutMissionController": [
        "SandBox.Missions.MissionLogics.HideoutMissionController",
        "TaleWorlds.MountAndBlade.Source.Missions.HideoutPhasedMissionController",
    ],
    "PrisonBreakMissionController": [
        "SandBox.Missions.MissionLogics.PrisonBreakMissionController",
        "SandBox.Missions.MissionLogics.Towns.PrisonBreakMissionController",
    ],
    "LocationCharactersMissionController": ["SandBox.Missions.MissionLogics.LocationCharactersMissionController"],
    "MissionFightHandler": ["SandBox.Missions.MissionLogics.MissionFightHandler"],
    "MissionAgentPanicHandler": ["SandBox.Missions.MissionLogics.MissionAgentPanicHandler"],
    "MissionConversationHandler": ["SandBox.Missions.MissionLogics.MissionConversationHandler"],
    "MissionFacialAnimationHandler": ["SandBox.Missions.MissionLogics.MissionFacialAnimationHandler"],
    "MissionAgentLookHandler": ["SandBox.Missions.MissionLogics.MissionAgentLookHandler"],
    "MissionOptionsComponent": ["SandBox.Missions.MissionLogics.MissionOptionsComponent"],
    "MissionBoundaryPlacer": [
        "TaleWorlds.MountAndBlade.MissionBoundaryPlacer",
        "SandBox.Missions.MissionLogics.MissionBoundaryPlacer",
    ],
    "MissionBoundaryCrossingHandler": ["SandBox.Missions.MissionLogics.MissionBoundaryCrossingHandler"],

    # ---------------------------------------------------------------------
    # Sandbox usable objects aliases
    # ---------------------------------------------------------------------
    "AlleyMarker": ["SandBox.Objects.Usables.AlleyMarker"],
    "TownPassage": ["SandBox.Objects.Usables.TownPassage"],
    "VillagePosition": ["SandBox.Objects.Usables.VillagePosition"],
    "CommonAreaMarker": ["SandBox.Objects.Usables.CommonAreaMarker"],

    # ---------------------------------------------------------------------
    # Module / submodule aliases
    # ---------------------------------------------------------------------
    "MBSubModuleBase": ["TaleWorlds.MountAndBlade.MBSubModuleBase"],
    "Module": ["TaleWorlds.MountAndBlade.Module"],
    "ModuleHelper": ["TaleWorlds.MountAndBlade.ModuleHelper"],
    "ModuleInfo": ["TaleWorlds.MountAndBlade.ModuleInfo"],
}
# Short-name fallback guesses. These are only used for type queries, not for Parent.Member exact matching.

KNOWN_NAMESPACES = [
    # ---------------------------------------------------------------------
    # High-value exact namespaces first.
    # These should resolve common short queries before broad CampaignSystem
    # fallback grabs unrelated pages.
    # ---------------------------------------------------------------------
    "TaleWorlds.MountAndBlade",
    "TaleWorlds.MountAndBlade.View",
    "TaleWorlds.MountAndBlade.View.Screen",
    "TaleWorlds.MountAndBlade.View.MissionViews",
    "TaleWorlds.MountAndBlade.ViewModelCollection",
    "TaleWorlds.MountAndBlade.Source",
    "TaleWorlds.MountAndBlade.Source.Missions",

    "TaleWorlds.Core",
    "TaleWorlds.Engine",
    "TaleWorlds.Library",
    "TaleWorlds.Localization",
    "TaleWorlds.ObjectSystem",
    "TaleWorlds.SaveSystem",
    "TaleWorlds.ScreenSystem",

    # ---------------------------------------------------------------------
    # Campaign root + common campaign systems.
    # ---------------------------------------------------------------------
    "TaleWorlds.CampaignSystem",
    "TaleWorlds.CampaignSystem.Actions",
    "TaleWorlds.CampaignSystem.AgentOrigins",
    "TaleWorlds.CampaignSystem.Army",
    "TaleWorlds.CampaignSystem.BarterSystem",
    "TaleWorlds.CampaignSystem.CampaignBehaviors",
    "TaleWorlds.CampaignSystem.CharacterCreationContent",
    "TaleWorlds.CampaignSystem.CharacterDevelopment",
    "TaleWorlds.CampaignSystem.ComponentInterfaces",
    "TaleWorlds.CampaignSystem.Conversation",
    "TaleWorlds.CampaignSystem.CraftingSystem",
    "TaleWorlds.CampaignSystem.Election",
    "TaleWorlds.CampaignSystem.Encounters",
    "TaleWorlds.CampaignSystem.Extensions",
    "TaleWorlds.CampaignSystem.GameMenus",
    "TaleWorlds.CampaignSystem.Issues",
    "TaleWorlds.CampaignSystem.LogEntries",
    "TaleWorlds.CampaignSystem.Map",
    "TaleWorlds.CampaignSystem.MapEvents",
    "TaleWorlds.CampaignSystem.Notables",
    "TaleWorlds.CampaignSystem.Party",
    "TaleWorlds.CampaignSystem.Party.PartyComponents",
    "TaleWorlds.CampaignSystem.Roster",
    "TaleWorlds.CampaignSystem.SandBox",
    "TaleWorlds.CampaignSystem.SceneInformationPopupTypes",
    "TaleWorlds.CampaignSystem.Settlements",
    "TaleWorlds.CampaignSystem.Settlements.Buildings",
    "TaleWorlds.CampaignSystem.Settlements.Locations",
    "TaleWorlds.CampaignSystem.Settlements.Workshops",
    "TaleWorlds.CampaignSystem.Siege",
    "TaleWorlds.CampaignSystem.TournamentGames",

    # ---------------------------------------------------------------------
    # Campaign viewmodel namespaces.
    # ---------------------------------------------------------------------
    "TaleWorlds.CampaignSystem.ViewModelCollection",
    "TaleWorlds.CampaignSystem.ViewModelCollection.ArmyManagement",
    "TaleWorlds.CampaignSystem.ViewModelCollection.Barter",
    "TaleWorlds.CampaignSystem.ViewModelCollection.CharacterDeveloper",
    "TaleWorlds.CampaignSystem.ViewModelCollection.CharacterDeveloper.PerkSelection",
    "TaleWorlds.CampaignSystem.ViewModelCollection.ClanManagement",
    "TaleWorlds.CampaignSystem.ViewModelCollection.ClanManagement.Categories",
    "TaleWorlds.CampaignSystem.ViewModelCollection.Conversation",
    "TaleWorlds.CampaignSystem.ViewModelCollection.Crafting",
    "TaleWorlds.CampaignSystem.ViewModelCollection.Encyclopedia",
    "TaleWorlds.CampaignSystem.ViewModelCollection.Encyclopedia.Items",
    "TaleWorlds.CampaignSystem.ViewModelCollection.GameMenu",
    "TaleWorlds.CampaignSystem.ViewModelCollection.Inventory",
    "TaleWorlds.CampaignSystem.ViewModelCollection.KingdomManagement",
    "TaleWorlds.CampaignSystem.ViewModelCollection.Map",
    "TaleWorlds.CampaignSystem.ViewModelCollection.Map.MapBar",
    "TaleWorlds.CampaignSystem.ViewModelCollection.Map.MapNotificationTypes",
    "TaleWorlds.CampaignSystem.ViewModelCollection.Map.MarriageOfferPopup",
    "TaleWorlds.CampaignSystem.ViewModelCollection.Nameplate",
    "TaleWorlds.CampaignSystem.ViewModelCollection.Party",
    "TaleWorlds.CampaignSystem.ViewModelCollection.Party.PartyTroopManagerPopUp",
    "TaleWorlds.CampaignSystem.ViewModelCollection.Quests",
    "TaleWorlds.CampaignSystem.ViewModelCollection.Scoreboard",
    "TaleWorlds.CampaignSystem.ViewModelCollection.Settlement",
    "TaleWorlds.CampaignSystem.ViewModelCollection.Settlement.Map",
    "TaleWorlds.CampaignSystem.ViewModelCollection.WeaponCrafting",

    # ---------------------------------------------------------------------
    # SandBox root + campaign behaviors.
    # ---------------------------------------------------------------------
    "SandBox",
    "SandBox.Actions",
    "SandBox.AgentBehaviors",
    "SandBox.CampaignBehaviors",
    "SandBox.CampaignBehaviors.AiBehaviors",
    "SandBox.CampaignBehaviors.Conversation",
    "SandBox.CampaignBehaviors.Issues",
    "SandBox.CampaignBehaviors.Towns",
    "SandBox.CampaignBehaviors.Villages",
    "SandBox.Conversation",
    "SandBox.Conversation.MissionLogics",
    "SandBox.GameComponents",
    "SandBox.GameComponents.Map",
    "SandBox.GameComponents.Party",
    "SandBox.GameComponents.Sandbox",
    "SandBox.GameComponents.Siege",
    "SandBox.GameComponents.Tournament",

    # ---------------------------------------------------------------------
    # SandBox missions and mission logic.
    # These are important for settlement scenes, wanderers, guards, taverns,
    # alleys, hideouts, prison breaks, and agent behavior.
    # ---------------------------------------------------------------------
    "SandBox.Missions",
    "SandBox.Missions.AgentBehaviors",
    "SandBox.Missions.MissionLogics",
    "SandBox.Missions.MissionLogics.Arena",
    "SandBox.Missions.MissionLogics.Castles",
    "SandBox.Missions.MissionLogics.Hideout",
    "SandBox.Missions.MissionLogics.Towns",
    "SandBox.Missions.MissionLogics.Villages",
    "SandBox.Missions.MissionLogics.Quest",
    "SandBox.Missions.MissionLogics.Tournament",
    "SandBox.Missions.MissionLogics.PrisonBreak",
    "SandBox.Missions.MissionLogics.Equipment",
    "SandBox.Missions.MissionLogics.Siege",
    "SandBox.Missions.MissionLogics.Conversation",
    "SandBox.Missions.MissionLogics.Agent",
    "SandBox.Missions.MissionLogics.AI",

    # ---------------------------------------------------------------------
    # SandBox objects / usables / scene objects.
    # ---------------------------------------------------------------------
    "SandBox.Objects",
    "SandBox.Objects.AreaMarkers",
    "SandBox.Objects.AnimationPoints",
    "SandBox.Objects.Usables",
    "SandBox.Objects.Usables.Towns",
    "SandBox.Objects.Usables.Villages",
    "SandBox.Objects.Usables.Castles",
    "SandBox.Objects.Usables.Arenas",
    "SandBox.Objects.Usables.Siege",
    "SandBox.Objects.Usables.MissionObjects",
    "SandBox.Objects.Siege",
    "SandBox.Objects.Siege.Machines",
    "SandBox.Objects.Siege.MachineComponents",

    # ---------------------------------------------------------------------
    # SandBox views / screens / viewmodels.
    # ---------------------------------------------------------------------
    "SandBox.View",
    "SandBox.View.Map",
    "SandBox.View.Missions",
    "SandBox.View.Missions.MissionLogics",
    "SandBox.ViewModelCollection",
    "SandBox.ViewModelCollection.Map",
    "SandBox.ViewModelCollection.Nameplate",
    "SandBox.ViewModelCollection.SaveLoad",
    "SandBox.ViewModelCollection.Tournament",

    # ---------------------------------------------------------------------
    # StoryMode root + common subnamespaces.
    # ---------------------------------------------------------------------
    "StoryMode",
    "StoryMode.Actions",
    "StoryMode.Behaviors",
    "StoryMode.CampaignBehaviors",
    "StoryMode.CharacterCreationContent",
    "StoryMode.Conversations",
    "StoryMode.GameComponents",
    "StoryMode.Missions",
    "StoryMode.Missions.MissionLogics",
    "StoryMode.Objects",
    "StoryMode.Quests",
    "StoryMode.StoryModePhases",
    "StoryMode.View",
    "StoryMode.ViewModelCollection",

    # ---------------------------------------------------------------------
    # TaleWorlds module / launcher / platform namespaces.
    # Useful for MBSubModuleBase, ModuleInfo, ModuleHelper, load order,
    # module dependency, and startup diagnostics.
    # ---------------------------------------------------------------------
    "TaleWorlds.ModuleManager",
    "TaleWorlds.DotNet",
    "TaleWorlds.Engine.Options",
    "TaleWorlds.InputSystem",
    "TaleWorlds.TwoDimension",
    "TaleWorlds.TwoDimension.Standalone",
    "TaleWorlds.PlatformService",
    "TaleWorlds.Library.NewsManager",
    "TaleWorlds.Library.CodeGeneration",
    "TaleWorlds.Library.EventSystem",

    # ---------------------------------------------------------------------
    # Gauntlet / UI namespaces.
    # These help when requesting screen, layer, widget, and VM docs.
    # ---------------------------------------------------------------------
    "TaleWorlds.GauntletUI",
    "TaleWorlds.GauntletUI.BaseTypes",
    "TaleWorlds.GauntletUI.Data",
    "TaleWorlds.GauntletUI.Data.Generated",
    "TaleWorlds.GauntletUI.ExtraWidgets",
    "TaleWorlds.GauntletUI.Layout",
    "TaleWorlds.GauntletUI.PrefabSystem",
    "TaleWorlds.GauntletUI.Texture",
    "TaleWorlds.GauntletUI.TooltipExtensions",
    "TaleWorlds.GauntletUI.Widgets",

    # ---------------------------------------------------------------------
    # MountAndBlade multiplayer / network namespaces.
    # Not always needed for campaign mods, but useful if API docs include
    # MissionNetwork, network components, or multiplayer mission behaviors.
    # ---------------------------------------------------------------------
    "TaleWorlds.MountAndBlade.Network",
    "TaleWorlds.MountAndBlade.Network.Messages",
    "TaleWorlds.MountAndBlade.Multiplayer",
    "TaleWorlds.MountAndBlade.Multiplayer.Admin",
    "TaleWorlds.MountAndBlade.Multiplayer.GauntletUI",
    "TaleWorlds.MountAndBlade.Multiplayer.View",
    "TaleWorlds.MountAndBlade.Multiplayer.ViewModelCollection",

    # ---------------------------------------------------------------------
    # MountAndBlade viewmodel subnamespaces.
    # ---------------------------------------------------------------------
    "TaleWorlds.MountAndBlade.ViewModelCollection.Scoreboard",
    "TaleWorlds.MountAndBlade.ViewModelCollection.HUD",
    "TaleWorlds.MountAndBlade.ViewModelCollection.HUD.FormationMarker",
    "TaleWorlds.MountAndBlade.ViewModelCollection.HUD.KillFeed",
    "TaleWorlds.MountAndBlade.ViewModelCollection.HUD.Mission",
    "TaleWorlds.MountAndBlade.ViewModelCollection.Order",
    "TaleWorlds.MountAndBlade.ViewModelCollection.BannerBuilder",
    "TaleWorlds.MountAndBlade.ViewModelCollection.GameOptions",
    "TaleWorlds.MountAndBlade.ViewModelCollection.GameOver",
    "TaleWorlds.MountAndBlade.ViewModelCollection.Multiplayer",
    "TaleWorlds.MountAndBlade.ViewModelCollection.PhotoMode",

    # ---------------------------------------------------------------------
    # Core viewmodel subnamespaces.
    # ---------------------------------------------------------------------
    "TaleWorlds.Core.ViewModelCollection",
    "TaleWorlds.Core.ViewModelCollection.BannerEditor",
    "TaleWorlds.Core.ViewModelCollection.Information",
    "TaleWorlds.Core.ViewModelCollection.Selector",
    "TaleWorlds.Core.ViewModelCollection.Generic",
    "TaleWorlds.Core.ViewModelCollection.Tutorial",
]




@dataclasses.dataclass
class IndexEntry:
    name: str
    url: str
    kind: str
    source: str


@dataclasses.dataclass
class Member:
    section: str
    kind: str
    name: str
    signature: str
    return_type: str = ""
    description: str = ""
    url: str = ""
    inherited_from: str = ""


@dataclasses.dataclass
class ApiDoc:
    query: str
    resolved_name: str = ""
    title: str = ""
    url: str = ""
    kind: str = ""
    warnings: List[str] = dataclasses.field(default_factory=list)
    enums: Dict[str, List[str]] = dataclasses.field(default_factory=dict)
    members: List[Member] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class QueryTarget:
    query: str
    entry: Optional[IndexEntry]
    parent_query: str = ""
    member_query: str = ""


IDENT_RE = r"[A-Za-z_][A-Za-z0-9_]*(?:<[^>\n]+>)?"
SEGMENT_RE = rf"(?:{IDENT_RE}|this\[[^\]\n]+\])"
QUERY_RE = re.compile(rf"^{SEGMENT_RE}(?:\.{SEGMENT_RE})*(?:\([^)\n]*\))?$")


def eprint(*parts: object) -> None:
    print(*parts, file=sys.stderr)


def clean_text(value: str) -> str:
    value = html.unescape(value or "").replace("\xa0", " ").replace("::", ".")
    value = re.sub(r"\s+", " ", value)
    return value.strip()


def compact(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", clean_text(value).lower())


def short_name(value: str) -> str:
    value = re.sub(r"<[^>]+>", "", clean_text(value))
    value = re.sub(r"\([^)]*\)", "", value)
    parts = [p for p in value.split(".") if p]
    return parts[-1] if parts else value


def strip_call(value: str) -> str:
    value = clean_text(value)
    value = re.sub(r"\([^)]*\)", "", value)
    return value.strip()


def strip_generics(value: str) -> str:
    return re.sub(r"<[^>]+>", "", clean_text(value)).strip()


def canonical_query(value: str) -> str:
    value = clean_text(value).strip().strip("`")
    value = value.replace("::", ".")
    value = re.sub(r"\s+", " ", value)
    return value


def normalize_query_line(line: str) -> str:
    """Accept only one API type/member token per line. Ignore markdown/prose."""
    line = html.unescape(line or "").strip()
    if not line:
        return ""

    # Hard ignores for common markdown/prose lines.
    if line.startswith(("```", "<!--", "---")):
        return ""
    if line.startswith("#"):
        return ""
    if line.lower().startswith(("generate ", "goal:", "main goal:", "output ", "for every ", "need examples", "examples:", "notes:")):
        return ""

    # Remove bullet/numbering/checkbox markdown.
    line = re.sub(r"^\s*[-*+]\s+", "", line)
    line = re.sub(r"^\s*\d+[.)]\s+", "", line)
    line = re.sub(r"^\s*\[[ xX]\]\s+", "", line)

    # Strip inline code fences and trailing comment.
    line = line.strip().strip("`").strip()
    line = re.sub(r"\s+#.*$", "", line).strip()
    line = line.rstrip(",;")

    # Remove obvious markdown emphasis.
    line = line.strip("*_").strip()

    # Keep only a clean one-token query.
    if not QUERY_RE.match(line):
        return ""

    return line


def kind_from_url(url: str) -> str:
    base = urlparse(url).path.rsplit("/", 1)[-1]
    if base.startswith("class_"):
        return "class"
    if base.startswith("struct_"):
        return "struct"
    if base.startswith("interface_"):
        return "interface"
    if base.startswith("namespace_"):
        return "namespace"
    return "page"


def title_entity_name(title: str) -> str:
    title = clean_text(title)
    title = re.sub(r"\b(sealed|abstract|static)\b", "", title, flags=re.I)
    title = clean_text(title)
    m = re.match(r"^(.*?)\s+(Class|Struct|Interface|Namespace|Enumeration|Enum)\s+Reference\b", title, flags=re.I)
    if m:
        return clean_text(m.group(1))
    parts = title.split()
    return parts[0] if parts else ""


def cache_key(url: str) -> str:
    clean = urldefrag(url)[0]
    parsed = urlparse(clean)
    raw = parsed.netloc + parsed.path
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw).strip("_")
    if len(safe) > 180:
        safe = safe[:150] + "_" + hashlib.sha256(clean.encode()).hexdigest()[:16]
    return safe


def text_of(tag: Optional[Tag]) -> str:
    return clean_text(tag.get_text(" ", strip=True)) if tag else ""


def soup_title(soup: BeautifulSoup) -> str:
    tag = soup.find(class_="title") or soup.find("h1") or soup.find("title")
    return text_of(tag)


def remove_noise(value: str) -> str:
    value = clean_text(value)
    value = re.sub(r"Generated by\s+\d+\.\d+\.\d+.*$", "", value)
    return clean_text(value)


def clean_signature(value: str) -> str:
    value = remove_noise(value)
    value = value.replace(" :: ", ".").replace("::", ".")
    value = re.sub(r"\s+([,;)>\]])", r"\1", value)
    value = re.sub(r"([(<\[])\s+", r"\1", value)
    value = re.sub(r"\s+", " ", value)
    return value.strip()


def signature_name(signature: str) -> str:
    before = clean_text(signature).split("(", 1)[0]
    before = strip_generics(before)
    ids = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", before)
    return ids[-1] if ids else clean_text(signature)


def member_base_name(member_query: str) -> str:
    value = clean_text(member_query)
    value = re.sub(r"\([^)]*\)", "", value)
    value = strip_generics(value)
    value = value.split(".")[-1]
    if value.startswith("this["):
        return "this"
    return value.strip()


def member_kind(section: str) -> str:
    low = section.lower()
    if "enum" in low or "public types" in low:
        return "type"
    if "function" in low or "constructor" in low:
        return "method"
    if "propert" in low:
        return "property"
    if "event" in low:
        return "event"
    if "attribute" in low or "data" in low:
        return "field"
    return "member"


def inherited_from(section: str) -> str:
    m = re.search(r"inherited from\s+(.+)$", section, flags=re.I)
    return clean_text(m.group(1)) if m else ""


def resolution_candidates(query: str) -> List[str]:
    """Return exact query + alias-expanded candidates in stable order."""
    q = strip_call(canonical_query(query))
    q_no_generic = strip_generics(q)

    names: List[str] = [q, q_no_generic]
    keys = [q, q_no_generic, short_name(q), short_name(q_no_generic)]

    for key in keys:
        for alias in ALIASES.get(key, []):
            names.append(alias)

    out: List[str] = []
    seen = set()

    for name in names:
        name = strip_call(canonical_query(name))
        if not name or name in seen:
            continue
        seen.add(name)
        out.append(name)

    return out


class Fetcher:
    def __init__(self, cache_dir: Path, refresh_pages: bool = False, timeout: float = 15.0, verbose: bool = False):
        self.cache_dir = cache_dir
        self.refresh_pages = refresh_pages
        self.timeout = timeout
        self.verbose = verbose
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.local = threading.local()
        self.lock = threading.Lock()
        self.memory_cache: Dict[str, str] = {}

    def session(self) -> requests.Session:
        sess = getattr(self.local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.headers.update({"User-Agent": USER_AGENT})
            self.local.session = sess
        return sess

    def get(self, url: str, force_refresh: bool = False) -> str:
        url = urldefrag(url)[0]

        with self.lock:
            if not force_refresh and not self.refresh_pages and url in self.memory_cache:
                return self.memory_cache[url]

        path = self.cache_dir / cache_key(url)
        if path.exists() and not self.refresh_pages and not force_refresh:
            text = path.read_text("utf-8", errors="replace")
            with self.lock:
                self.memory_cache[url] = text
            return text

        if self.verbose:
            eprint("[fetch]", url)

        r = self.session().get(url, timeout=self.timeout)
        r.raise_for_status()
        text = r.text

        with self.lock:
            path.write_text(text, "utf-8", errors="replace")
            self.memory_cache[url] = text

        return text


class TargetedIndex:
    def __init__(self, base_url: str, fetcher: Fetcher, cache_dir: Path, refresh_index: bool = False, verbose: bool = False):
        self.base_url = base_url.rstrip("/") + "/"
        self.fetcher = fetcher
        self.cache_dir = cache_dir
        self.refresh_index = refresh_index
        self.verbose = verbose
        self.index_path = cache_dir / "targeted_index.json"
        self.entries: List[IndexEntry] = []
        self.by_full: Dict[str, IndexEntry] = {}
        self.by_short: Dict[str, List[IndexEntry]] = {}

    def load(self) -> None:
        if self.index_path.exists() and not self.refresh_index:
            data = json.loads(self.index_path.read_text("utf-8", errors="replace"))
            self.entries = [IndexEntry(**x) for x in data.get("entries", [])]
            self._build_maps()
            if self.verbose:
                eprint(f"[index-cache] {len(self.entries)} entries")
            return

        started = time.time()
        entries: List[IndexEntry] = []

        for page in INDEX_PAGES:
            url = urljoin(self.base_url, page)
            try:
                text = self.fetcher.get(url, force_refresh=self.refresh_index)
            except Exception as exc:
                eprint(f"[warn] failed index page {url}: {exc}")
                continue

            entries.extend(self._parse_index_html(text, url, page))

        self.entries = self._dedupe(entries)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.index_path.write_text(
            json.dumps({"entries": [dataclasses.asdict(e) for e in self.entries]}, indent=2),
            "utf-8",
        )
        self._build_maps()

        if self.verbose:
            eprint(f"[index-built] {len(self.entries)} entries in {time.time() - started:.2f}s")

    def _parse_index_html(self, text: str, page_url: str, source: str) -> List[IndexEntry]:
        soup = BeautifulSoup(text, "html.parser")
        out: List[IndexEntry] = []

        for a in soup.find_all("a", href=True):
            href = a.get("href", "")
            if not href.endswith(".html"):
                continue
            if not href.startswith(PAGE_PREFIXES):
                continue

            url = urljoin(page_url, href)
            name = clean_text(a.get_text(" ", strip=True)).replace("::", ".")
            if not name:
                continue

            out.append(IndexEntry(name=name, url=urldefrag(url)[0], kind=kind_from_url(url), source=source))

        return out

    def _dedupe(self, entries: Iterable[IndexEntry]) -> List[IndexEntry]:
        by_url: Dict[str, IndexEntry] = {}

        for e in entries:
            old = by_url.get(e.url)
            if old is None or e.name.count(".") > old.name.count("."):
                by_url[e.url] = e

        return sorted(by_url.values(), key=lambda e: (e.name.lower(), e.url))

    def _build_maps(self) -> None:
        self.by_full.clear()
        self.by_short.clear()

        for e in self.entries:
            self.by_full.setdefault(compact(e.name), e)
            self.by_short.setdefault(compact(short_name(e.name)), []).append(e)

    def resolve(self, query: str, allow_short_fallback: bool = True) -> Optional[IndexEntry]:
        q = strip_call(canonical_query(query))
        q_no_generic = strip_generics(q)
        names = [q, q_no_generic]

        for a in ALIASES.get(q, []):
            names.append(a)
        for a in ALIASES.get(q_no_generic, []):
            names.append(a)
        for a in ALIASES.get(short_name(q), []):
            names.append(a)
        for a in ALIASES.get(short_name(q_no_generic), []):
            names.append(a)

        # Short-name input fallback only for real type/class queries.
        if "." not in q_no_generic:
            for ns in KNOWN_NAMESPACES:
                names.append(f"{ns}.{q_no_generic}")

        for name in names:
            hit = self.by_full.get(compact(name))
            if hit:
                return hit

        if not allow_short_fallback:
            return None

        hits = self.by_short.get(compact(short_name(q_no_generic)), [])
        if not hits:
            return None

        # Prefer CampaignSystem > Core > TaleWorlds > non-namespace pages > shorter names.
        def score(e: IndexEntry) -> Tuple[int, int, int, int, int]:
            return (
                1 if e.name.startswith("TaleWorlds.CampaignSystem") else 0,
                1 if e.name.startswith("TaleWorlds.Core") else 0,
                1 if e.name.startswith("TaleWorlds.") else 0,
                1 if e.kind != "namespace" else 0,
                -len(e.name),
            )

        hits = sorted(hits, key=score, reverse=True)
        return hits[0]


def parse_summary_members(soup: BeautifulSoup, page_url: str) -> List[Member]:
    members: List[Member] = []
    current_section = "Member Summary"

    for table in soup.find_all("table", class_=lambda c: c and "memberdecls" in c):
        for tr in table.find_all("tr", recursive=False):
            classes = tr.get("class", [])

            if "heading" in classes:
                heading = text_of(tr)
                if heading:
                    current_section = heading
                continue

            left = tr.find("td", class_=lambda c: c and "memItemLeft" in c)
            right = tr.find("td", class_=lambda c: c and "memItemRight" in c)
            if not left and not right:
                continue

            ret = text_of(left)
            sig_right = text_of(right)
            sig = clean_signature((ret + " " + sig_right).strip())
            if not sig:
                continue

            a = right.find("a", href=True) if right else None
            url = urljoin(page_url, a.get("href")) if a else page_url
            name = text_of(a) if a else signature_name(sig)

            desc = ""
            nxt = tr.find_next_sibling("tr", class_=lambda c: c and "memdesc" in c)
            if nxt:
                desc = text_of(nxt)

            members.append(Member(
                section=current_section,
                kind=member_kind(current_section),
                name=name,
                signature=sig,
                return_type=ret,
                description=desc,
                url=urldefrag(url)[0],
                inherited_from=inherited_from(current_section),
            ))

    return members


def memproto_signature(proto: Tag) -> Tuple[str, str, str]:
    memtype = text_of(proto.find(class_=lambda c: c and "memtype" in c))
    memname_tag = proto.find(class_=lambda c: c and "memname" in c)
    memname = text_of(memname_tag)

    signature = clean_signature((memtype + " " + memname).strip()) if memname else clean_signature(text_of(proto))

    name = ""
    if memname_tag:
        a = memname_tag.find("a")
        if a:
            name = text_of(a)

    if not name:
        name = signature_name(signature)

    return signature, name, memtype


def parse_detail_members(soup: BeautifulSoup, page_url: str) -> List[Member]:
    members: List[Member] = []

    for item in soup.find_all("div", class_=lambda c: c and "memitem" in c):
        current_section = "Detailed Members"
        prev = item.find_previous(["h2", "h3"])
        if prev:
            heading = text_of(prev)
            if heading:
                current_section = heading

        proto = item.find("div", class_=lambda c: c and "memproto" in c)
        if not proto:
            continue

        signature, name, ret = memproto_signature(proto)
        if not signature:
            continue

        anchor = ""
        if item.get("id"):
            anchor = "#" + item.get("id")

        url = urljoin(page_url, anchor) if anchor else page_url
        memdoc = item.find("div", class_=lambda c: c and "memdoc" in c)
        desc = text_of(memdoc)

        members.append(Member(
            section=current_section,
            kind=member_kind(current_section),
            name=name,
            signature=signature,
            return_type=ret,
            description=desc,
            url=urldefrag(url)[0],
        ))

    return members


def parse_enums(soup: BeautifulSoup) -> Dict[str, List[str]]:
    enums: Dict[str, List[str]] = {}

    for item in soup.find_all("div", class_=lambda c: c and "memitem" in c):
        proto = item.find("div", class_=lambda c: c and "memproto" in c)
        if not proto:
            continue

        sig = text_of(proto)
        if "enum" not in sig.lower():
            continue

        _, name, _ = memproto_signature(proto)
        values: List[str] = []

        table = item.find("table", class_=lambda c: c and "fieldtable" in c)
        if table:
            for field in table.find_all(class_=lambda c: c and "fieldname" in c):
                val = text_of(field).rstrip(",")
                if val:
                    values.append(val)

        if values:
            enums[name] = values

    return enums


def dedupe_members(members: Iterable[Member]) -> List[Member]:
    out: List[Member] = []
    seen = set()

    for m in members:
        sig = clean_signature(m.signature)
        if not sig:
            continue

        key = (m.section, m.name, sig)
        if key in seen:
            continue

        seen.add(key)
        out.append(dataclasses.replace(m, signature=sig))

    return out


def member_matches(m: Member, desired_member: str) -> bool:
    desired = member_base_name(desired_member)
    desired_key = compact(desired)

    if not desired_key:
        return False

    name_key = compact(strip_generics(m.name))
    sig_name_key = compact(signature_name(m.signature))
    sig_key = compact(strip_generics(m.signature))

    if name_key == desired_key:
        return True
    if sig_name_key == desired_key:
        return True

    # Constructors often appear as Fully.Qualified.Type.TypeName.
    parts = [p for p in re.split(r"[.\s(<]", strip_generics(m.signature)) if p]
    if parts and compact(parts[-1]) == desired_key:
        return True

    # Generic methods: RegisterObject<T> -> RegisterObject.
    generic_name_match = re.search(rf"\b{re.escape(desired)}\s*<", strip_generics(m.signature) + "<")
    if generic_name_match:
        return True

    # Properties/fields appear as words in signatures.
    return re.search(rf"\b{re.escape(desired)}\b", strip_generics(m.signature)) is not None or desired_key in sig_key


def enum_matches_name(enum_name: str, desired_member: str) -> bool:
    desired = member_base_name(desired_member)
    desired_key = compact(desired)

    if not desired_key:
        return False

    enum_short = short_name(enum_name)

    return (
        compact(enum_name) == desired_key
        or compact(enum_short) == desired_key
        or compact(strip_generics(enum_name)) == desired_key
        or compact(strip_generics(enum_short)) == desired_key
    )


def filter_doc_to_member(doc: ApiDoc, member_query: str) -> ApiDoc:
    desired = member_base_name(member_query)

    member_matches_list = [m for m in doc.members if member_matches(m, member_query)]

    enum_matches_dict: Dict[str, List[str]] = {}
    for enum_name, values in doc.enums.items():
        if enum_matches_name(enum_name, member_query):
            enum_matches_dict[enum_name] = values

    filtered = dataclasses.replace(doc)
    filtered.query = doc.query
    filtered.resolved_name = f"{doc.resolved_name}.{desired}" if doc.resolved_name else desired
    filtered.members = member_matches_list
    filtered.enums = enum_matches_dict

    if not member_matches_list and not enum_matches_dict:
        filtered.warnings = list(filtered.warnings)
        filtered.warnings.append(
            f"Resolved parent page `{doc.resolved_name or doc.url}`, but no member or enum matched `{desired}`."
        )

    return filtered


def resolve_query_target(index: TargetedIndex, query: str) -> QueryTarget:
    q = strip_call(canonical_query(query))
    candidates = resolution_candidates(q)

    # 1. Exact full type/page resolution first, including alias-expanded forms.
    for candidate in candidates:
        exact = index.resolve(candidate, allow_short_fallback=False)
        if exact:
            return QueryTarget(query=query, entry=exact)

    # 2. Parent.Member resolution.
    # Important v3 fix: allow namespace parents too, because many useful
    # Bannerlord docs are namespace-level enums, e.g. TaleWorlds.Core.WeaponClass.
    for candidate in candidates:
        if "." not in candidate:
            continue

        parts = candidate.split(".")
        for cut in range(len(parts) - 1, 0, -1):
            parent_query = ".".join(parts[:cut])
            member_query = ".".join(parts[cut:])

            parent = index.resolve(parent_query, allow_short_fallback=True)
            if parent and parent.kind in {"class", "struct", "interface", "namespace"}:
                return QueryTarget(
                    query=query,
                    entry=parent,
                    parent_query=parent_query,
                    member_query=member_query,
                )

    # 3. Last fallback: normal short type resolution using all candidates.
    for candidate in candidates:
        fallback = index.resolve(candidate, allow_short_fallback=True)
        if fallback:
            return QueryTarget(query=query, entry=fallback)

    return QueryTarget(query=query, entry=None)


def extract_doc(query: str, entry: Optional[IndexEntry], fetcher: Fetcher) -> ApiDoc:
    if entry is None:
        return ApiDoc(query=query, warnings=[f"Could not resolve API page for: {query}"])

    try:
        html_text = fetcher.get(entry.url)
    except Exception as exc:
        return ApiDoc(
            query=query,
            resolved_name=entry.name,
            url=entry.url,
            kind=entry.kind,
            warnings=[f"Fetch failed: {exc}"],
        )

    soup = BeautifulSoup(html_text, "html.parser")
    title = soup_title(soup)
    resolved = title_entity_name(title) or entry.name

    doc = ApiDoc(
        query=query,
        resolved_name=resolved,
        title=title,
        url=entry.url,
        kind=entry.kind,
    )

    doc.enums = parse_enums(soup)
    doc.members = dedupe_members(parse_summary_members(soup, entry.url) + parse_detail_members(soup, entry.url))

    if not doc.members and not doc.enums:
        doc.warnings.append("No Doxygen member blocks found on page.")

    return doc


def extract_target_doc(target: QueryTarget, fetcher: Fetcher) -> ApiDoc:
    doc = extract_doc(target.query, target.entry, fetcher)

    if target.member_query and target.entry is not None:
        doc = filter_doc_to_member(doc, target.member_query)

    return doc


def read_queries(args: argparse.Namespace) -> List[str]:
    raw: List[str] = []

    if args.input:
        raw.extend(Path(args.input).read_text("utf-8", errors="replace").splitlines())

    raw.extend(args.queries or [])

    if not raw and not sys.stdin.isatty():
        raw.extend(sys.stdin.read().splitlines())

    out: List[str] = []
    seen = set()

    for line in raw:
        q = normalize_query_line(line)
        if not q:
            continue

        if q not in seen:
            seen.add(q)
            out.append(q)

    return out


def docs_to_json(docs: List[ApiDoc]) -> str:
    return json.dumps([dataclasses.asdict(d) for d in docs], indent=2, ensure_ascii=False)


def markdown_escape_backticks(value: str) -> str:
    return value.replace("`", "\\`")


def docs_to_markdown(docs: List[ApiDoc], descriptions: bool = True) -> str:
    out: List[str] = [f"<!-- Generated by {SCRIPT_ID} build {SCRIPT_BUILD} -->"]

    for doc in docs:
        out.append(f"\n# {doc.query}")

        if doc.resolved_name:
            out.append(f"**Resolved:** `{markdown_escape_backticks(doc.resolved_name)}`")
        if doc.title:
            out.append(f"**Title:** {doc.title}")
        out.append(f"**URL:** {doc.url}")
        if doc.kind:
            out.append(f"**Kind:** {doc.kind}")

        if doc.warnings:
            out.append("\n## Warnings")
            for w in doc.warnings:
                out.append(f"- {w}")

        if doc.enums:
            out.append("\n## Enums")
            for enum_name, values in sorted(doc.enums.items()):
                out.append(f"### {enum_name}")
                for val in values:
                    out.append(f"- `{val}`")

        if doc.members:
            out.append("\n## Members")
            by_section: Dict[str, List[Member]] = {}
            for m in doc.members:
                by_section.setdefault(m.section or "Members", []).append(m)

            for section, members in by_section.items():
                out.append(f"### {section}")
                for m in members:
                    prefix = ""
                    if m.kind:
                        prefix = f"**{m.kind}:** "
                    out.append(f"- {prefix}`{markdown_escape_backticks(m.signature)}`")
                    if m.inherited_from:
                        out.append(f"  - inherited from `{markdown_escape_backticks(m.inherited_from)}`")
                    if descriptions and m.description:
                        out.append(f"  - {m.description}")
                    if m.url and "#" in m.url:
                        out.append(f"  - URL: {m.url}")

        if not doc.enums and not doc.members and not doc.warnings:
            out.append("\n_No members extracted._")

        out.append("\n---")

    return "\n".join(out).rstrip() + "\n"


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Fast targeted Bannerlord Doxygen API doc grabber with Parent.Member support.")
    p.add_argument("queries", nargs="*", help="API type/member names, e.g. CharacterObject TroopRoster.AddToCounts")
    p.add_argument("--version", default="1.2.10", help="Bannerlord API version, e.g. 1.2.10")
    p.add_argument("--base-url", default="", help="Override base URL. Default uses --version.")
    p.add_argument("--input", "-i", default="", help="Input query file, one type/member per line.")
    p.add_argument("--out", "-o", default="", help="Output file. If omitted, prints to stdout.")
    p.add_argument("--format", choices=("markdown", "json"), default="markdown")
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--timeout", type=float, default=15.0)
    p.add_argument("--cache-dir", default="", help="Cache directory. Default: .apidoc_cache/<version>")
    p.add_argument("--refresh-index", action="store_true", help="Rebuild index cache.")
    p.add_argument("--refresh-pages", action="store_true", help="Redownload API pages.")
    p.add_argument("--no-descriptions", action="store_true", help="Omit member descriptions from markdown.")
    p.add_argument("--verbose", action="store_true")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)

    base_url = args.base_url.strip() or DEFAULT_BASE_URL.format(version=args.version)
    cache_dir = Path(args.cache_dir) if args.cache_dir else Path(".apidoc_cache") / args.version

    fetcher = Fetcher(
        cache_dir=cache_dir / "pages",
        refresh_pages=args.refresh_pages,
        timeout=args.timeout,
        verbose=args.verbose,
    )

    index = TargetedIndex(
        base_url=base_url,
        fetcher=fetcher,
        cache_dir=cache_dir,
        refresh_index=args.refresh_index,
        verbose=args.verbose,
    )
    index.load()

    queries = read_queries(args)
    if not queries:
        eprint("[error] no valid API queries found. Put one type/member per line.")
        return 2

    targets = [resolve_query_target(index, q) for q in queries]

    if args.verbose:
        unresolved = sum(1 for t in targets if t.entry is None)
        member_targets = sum(1 for t in targets if t.member_query)
        eprint(f"[queries] {len(queries)} total, {member_targets} member filters, {unresolved} unresolved before fetch")

    started = time.time()
    docs_by_pos: Dict[int, ApiDoc] = {}

    max_workers = max(1, int(args.workers or 1))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {
            pool.submit(extract_target_doc, target, fetcher): i
            for i, target in enumerate(targets)
        }

        completed = 0
        for fut in as_completed(futures):
            i = futures[fut]
            completed += 1
            try:
                doc = fut.result()
            except Exception as exc:
                doc = ApiDoc(query=targets[i].query, warnings=[f"Unhandled extraction failure: {exc}"])

            docs_by_pos[i] = doc

            if args.verbose:
                suffix = ""
                if targets[i].member_query:
                    suffix = f" -> {targets[i].parent_query}.{targets[i].member_query}"
                eprint(f"[doc] {completed}/{len(targets)} {targets[i].query}{suffix}")

    docs = [docs_by_pos[i] for i in range(len(targets))]

    if args.format == "json":
        output = docs_to_json(docs)
    else:
        output = docs_to_markdown(docs, descriptions=not args.no_descriptions)

    if args.out:
        Path(args.out).write_text(output, "utf-8", errors="replace")
        if args.verbose:
            eprint(f"[done] {len(docs)} docs in {time.time() - started:.2f}s")
            eprint(f"Wrote {args.out}")
    else:
        print(output, end="")
        if args.verbose:
            eprint(f"[done] {len(docs)} docs in {time.time() - started:.2f}s")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
