"""
The MIT License (MIT)

Copyright (c) 2023 pkjmesra

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

"""

from enum import Enum

from PKDevTools.classes.DBManager import DBManager, PKUser, PKUserModel
from PKDevTools.classes.Pikey import PKPikey
from PKDevTools.classes.PKDateUtilities import PKDateUtilities


class PKSubscriptionModel(Enum):
    No_Subscription = 0
    One_Reg_Scan_Alerts_1_Day = 31
    One_Piped_Scan_Alerts_1_Day = 40
    All_Scans_1_Day = 130
    All_Scans_1_Week = 600
    All_Scans_1_Month = 2000
    All_Scans_6_Months = 11000
    All_Scans_1_Year = 22000


class PKUserSusbscriptions:
    @classmethod
    def subscriptionModelFromValue(self, subValue, dbManager=None):
        """Best model for an amount paid/entered: exact live price first, else the dearest model it covers.

        Uses the owner's current planconfig prices, so a price change applies to payments at once.
        No paid model matches -> No_Subscription.
        """
        try:
            amount = float(subValue)
        except (TypeError, ValueError):
            return PKSubscriptionModel.No_Subscription
        prices = self.livePrices(dbManager)
        paid = [(p, m) for m, p in prices.items() if m != PKSubscriptionModel.No_Subscription]
        for price, model in paid:
            if float(price) == amount:
                return model
        covered = [(p, m) for p, m in paid if float(p) <= amount]
        if not covered:
            return PKSubscriptionModel.No_Subscription
        best = max(covered, key=lambda pm: (float(pm[0]), pm[1].value))[1]
        print(f"The best model for {subValue} was found to be {best.value}")
        return best

    @classmethod
    def updateSubscriptions(self):
        try:
            dbManager = DBManager()
            users = dbManager.getUsers()
            for user in users:
                PKUserSusbscriptions.updateUserSubscription(user, dbManager)
        except BaseException:
            pass

    @classmethod
    def updateSubscription(
        self,
        userID,
        subscription: PKSubscriptionModel = PKSubscriptionModel.No_Subscription,
        subValue=0,
    ):
        dbManager = DBManager()
        user = None
        dbUsers = dbManager.getUserByID(userID=userID)
        if len(dbUsers) > 0:
            user = dbUsers[0]
            if subValue > 0 and (
                subscription.value != subValue
                or subscription.value < PKSubscriptionModel.All_Scans_1_Day.value
            ):
                # Update the balance instead of the standard subscription
                toppedUp = dbManager.topUpAlertSubscriptionBalance(
                    userID=userID, topup=subValue
                )
                if not toppedUp:
                    print(
                        f"Could not top-up alert balance {subValue} for user:{userID}"
                    )
                return
            user.subscriptionmodel = str(subscription.value)
        else:
            user = PKUser.userFromDBRecord(
                [userID, "", "", "", "", "", "", str(subscription.value), 0]
            )
        dbManager.updateUserModel(
            userID, PKUserModel.subscriptionmodel, str(subscription.value)
        )
        PKUserSusbscriptions.updateUserSubscription(user, dbManager)

    ALL_SCANS_MODEL_VALUE = {"ALL_1D": 130, "ALL_1W": 600, "ALL_1M": 2000, "ALL_6M": 11000, "ALL_1Y": 22000}

    # plan-config key that sets each model's price/validity. The model's enum VALUE stays its fixed id
    # (what users.subscriptionmodel stores); only the price a user is shown/charged follows planconfig.
    MODEL_PLAN_KEY = {
        "One_Reg_Scan_Alerts_1_Day": "DAILY", "One_Piped_Scan_Alerts_1_Day": "PIPED",
        "All_Scans_1_Day": "ALL_1D", "All_Scans_1_Week": "ALL_1W", "All_Scans_1_Month": "ALL_1M",
        "All_Scans_6_Months": "ALL_6M", "All_Scans_1_Year": "ALL_1Y",
    }
    DEFAULT_VALIDITY_DAYS = {"DAILY": 1, "PIPED": 1, "ALL_1D": 1, "ALL_1W": 7, "ALL_1M": 30, "ALL_6M": 182, "ALL_1Y": 365}

    @classmethod
    def _planConfig(self, dbManager=None):
        """The owner's live planconfig overrides ({} when the DB cannot be read: defaults apply)."""
        try:
            return (dbManager or DBManager()).getPlanConfig() or {}
        except Exception:
            return {}

    @classmethod
    def livePrices(self, dbManager=None, planConfig=None):
        """``{PKSubscriptionModel: price}`` with the owner's planconfig overrides applied, read now."""
        cfg = planConfig if planConfig is not None else self._planConfig(dbManager)
        prices = {}
        for model in PKSubscriptionModel:
            if model == PKSubscriptionModel.No_Subscription:
                prices[model] = 0
                continue
            override = (cfg.get(self.MODEL_PLAN_KEY[model.name]) or {}).get("price")
            prices[model] = override if override is not None else model.value
        return prices

    @classmethod
    def liveValidityDays(self, model, dbManager=None, planConfig=None):
        """Validity in days of ``model`` honouring the owner's planconfig override."""
        cfg = planConfig if planConfig is not None else self._planConfig(dbManager)
        key = self.MODEL_PLAN_KEY.get(model.name)
        override = (cfg.get(key) or {}).get("validityDays") if key else None
        return int(override) if override else self.DEFAULT_VALIDITY_DAYS.get(key, 1)

    @staticmethod
    def formatPrice(price):
        price = float(price)
        return str(int(price)) if price == int(price) else f"{price:g}"

    @classmethod
    def alertEntitlement(self, user: PKUser, dbManager: DBManager, today=None):
        """
        What the user holds in the alert tables right now, as (modelValue, validUntil, scans), or None.
        A subscribed scan is a one-day pass: 31 (regular) or 40 (piped), valid today. The ``ALL``
        scan id is an All_Scans package: its price tier, valid until its standing plan's last day.
        These are bought with the alerts balance, so no payment ever set ``users.subscriptionmodel``
        for them; this is what gives them a console login (PDF).
        """
        today = today or PKDateUtilities.YmdStringFromDate()
        try:
            alertUser = dbManager.alertsForUser(int(user.userid))
            jobs = [str(j).upper() for j in (getattr(alertUser, "scannerJobs", None) or []) if str(j).strip()]
            if not jobs:
                return None
            if "ALL" in jobs:
                value, until = PKSubscriptionModel.All_Scans_1_Day.value, today
                standing = dbManager.standingSubscriptions(int(user.userid)) if hasattr(dbManager, "standingSubscriptions") else []
                for sub in standing:
                    if str(sub.get("scannerId", "")).upper() == "ALL" and str(sub.get("validUntil") or "") >= until:
                        value = self.ALL_SCANS_MODEL_VALUE.get(str(sub.get("plan")).upper(), value)
                        until = str(sub["validUntil"])
                return value, until, ["ALL"]
            piped = any(j.startswith("P_") or ">|" in j for j in jobs)
            return (PKSubscriptionModel.One_Piped_Scan_Alerts_1_Day.value if piped
                    else PKSubscriptionModel.One_Reg_Scan_Alerts_1_Day.value), today, jobs
        except Exception as e:  # pragma: no cover
            from PKDevTools.classes.log import default_logger
            default_logger().debug(e, exc_info=True)
            return None

    @classmethod
    def claimFor(self, user: PKUser, dbManager: DBManager = None):
        """Signed PlanClaim token for the user's current model/validity (None if signing is not set up)."""
        from PKDevTools.classes import PlanClaim
        try:
            scans = []
            if dbManager is not None and hasattr(dbManager, "alertsForUser"):
                alertUser = dbManager.alertsForUser(int(user.userid))
                scans = [str(j).upper() for j in (getattr(alertUser, "scannerJobs", None) or []) if str(j).strip()]
            model = int(str(user.subscriptionmodel))
            name = PKUserSusbscriptions().subscriptionValueKeyPairs.get(str(model), "")
            return PlanClaim.issue(user.userid, model, user.otpvaliduntil, scans, plan=name)
        except Exception:  # pragma: no cover
            return None

    @classmethod
    def grantFromAlertPlans(self, user: PKUser, dbManager: DBManager):
        """
        Give a user who paid through the alerts balance the matching subscription model and validity
        (unless they already hold at least that), so the usual OTP PDF - and with it the console
        login - is created for them. Returns True when the user record was changed.
        """
        ent = self.alertEntitlement(user, dbManager)
        if ent is None:
            return False
        value, until, _ = ent
        current = str(user.subscriptionmodel or "")
        if current.isdigit() and int(current) >= value and str(user.otpvaliduntil or "") >= until:
            return False
        user.subscriptionmodel, user.otpvaliduntil = str(value), until
        dbManager.updateUserModel(user.userid, PKUserModel.subscriptionmodel, user.subscriptionmodel)
        dbManager.updateUserModel(user.userid, PKUserModel.otpvaliduntil, user.otpvaliduntil)
        return True

    @classmethod
    def updateUserSubscription(self, user: PKUser, dbManager: DBManager):
        self.grantFromAlertPlans(user, dbManager)
        # Let's remove the subscriptions for those for which the validity has already expired
        # or there is no subscription!
        # No subscription cases
        if (
            (
                user.subscriptionmodel is None
                or str(user.subscriptionmodel)
                == str(PKSubscriptionModel.No_Subscription.value)
                or str(user.subscriptionmodel) == ""
            )
            or
            # Validity of subscriptions expired!
            (
                user.otpvaliduntil is not None
                and len(user.otpvaliduntil) > 1
                and PKDateUtilities.dateFromYmdString(user.otpvaliduntil).date()
                < PKDateUtilities.currentDateTime().date()
            )
        ):
            # Remove such files and update user subscription back to
            # no_subscription
            PKPikey.removeSavedFile(str(user.userid))
            if len(str(user.subscriptionmodel)) > 0:
                print(f"Subscription being updated/removed for user:{user.userid}, subscription: {user.subscriptionmodel}, validity: {user.otpvaliduntil}")
                user.subscriptionmodel = "0"
                user.otpvaliduntil = ""
                otpUpdated, _ = dbManager.refreshOTPForUser(user)
                print(f"Subscription {'updated/removed'if otpUpdated else 'could NOT be updated/removed'} for user:{user.userid}")

        # Users having a valid existing subscription
        if (
            user.subscriptionmodel is not None
            and str(user.subscriptionmodel)
            != str(PKSubscriptionModel.No_Subscription.value)
            and len(str(user.subscriptionmodel)) > 1
        ) and (user.otpvaliduntil is not None and len(user.otpvaliduntil) > 1):
            # Update validity of subscription that are pre-existing
            # We just need to periodically update the OTP, leaving the
            # validity and subscription type unchanged.
            print(f"OTP being updated for user:{user.userid}, subscription: {user.subscriptionmodel}, validity: {user.otpvaliduntil}")
            created, fileKey = dbManager.refreshOTPForUser(user)
            if created:
                fileCreated = PKPikey.createFile(
                    str(user.userid), fileKey, "PKScreener",
                    claim=PKUserSusbscriptions.claimFor(user, dbManager)
                )
                print(f"OTP updated for user:{user.userid}")
                print(
                    f"Subscription file {'updated' if fileCreated else 'could NOT be updated'} for user:{user.userid}"
                )
            else:
                print(f"OTP could NOT be updated for user:{user.userid}")
                print(f"Subscription file could NOT be updated for user:{user.userid}")

        # Users having a valid existing subscription, probably the first time
        # subscription users
        if (
            user.subscriptionmodel is not None
            and str(user.subscriptionmodel)
            != str(PKSubscriptionModel.No_Subscription.value)
            and len(str(user.subscriptionmodel)) > 1
        ) and (user.otpvaliduntil is None or str(user.otpvaliduntil) == ""):
            # the subscription validity has not been updated so far
            # Update validity of subscription
            n = 1
            if user.subscriptionmodel == str(
                PKSubscriptionModel.All_Scans_1_Day.value):
                n = 1
            elif user.subscriptionmodel == str(
                PKSubscriptionModel.All_Scans_1_Week.value
            ):
                n = 6
            elif user.subscriptionmodel == str(
                PKSubscriptionModel.All_Scans_1_Month.value
            ):
                n = 29
            elif user.subscriptionmodel == str(
                PKSubscriptionModel.All_Scans_6_Months.value
            ):
                n = 179
            elif user.subscriptionmodel == str(
                PKSubscriptionModel.All_Scans_1_Year.value
            ):
                n = 364
            user.otpvaliduntil = PKDateUtilities.YmdStringFromDate(
                PKDateUtilities.currentDateTime(), n=n
            )
            created, fileKey = dbManager.refreshOTPForUser(user)
            if created:
                fileCreated = PKPikey.createFile(
                    str(user.userid), fileKey, "PKScreener",
                    claim=PKUserSusbscriptions.claimFor(user, dbManager)
                )
                print(
                    f"Subscription updated for user:{user.userid} to subscription: {user.subscriptionmodel}, validity: {user.otpvaliduntil}"
                )
                print(
                    f"Subscription file {'updated' if fileCreated else 'could NOT be updated'} for user:{user.userid}"
                )
            else:
                print(
                    f"Subscription could NOT be updated for user:{user.userid} to subscription: {user.subscriptionmodel}, validity: {user.otpvaliduntil}"
                )
                print(f"Subscription file could NOT be updated for user:{user.userid}")

    @classmethod
    def userExists(self, userID):
        dbManager = DBManager()
        dbusers = dbManager.getUserByID(userID)
        return len(dbusers) > 0

    @classmethod
    def userSubscribed(self, userID):
        dbManager = DBManager()
        dbusers = dbManager.getUserByID(userID)
        user = None
        if len(dbusers) > 0:
            user = dbusers[0]
        return (
            user is not None
            and (
                user.subscriptionmodel is not None
                and str(user.subscriptionmodel)
                != str(PKSubscriptionModel.No_Subscription.value)
                and len(str(user.subscriptionmodel)) > 1
            )
            and (
                user.otpvaliduntil is not None
                and len(user.otpvaliduntil) > 1
                and PKDateUtilities.dateFromYmdString(user.otpvaliduntil).date()
                >= PKDateUtilities.currentDateTime().date()
            )
        )

    @property
    def subscriptionKeyValuePairs(self):
        """``{model name: price}`` as shown to users: the owner's live planconfig prices."""
        prices = self.livePrices()
        return {m.name: self.formatPrice(prices[m]) for m in PKSubscriptionModel}

    @property
    def subscriptionValueKeyPairs(self):
        return {
            f"{PKSubscriptionModel.No_Subscription.value}": f"{str(PKSubscriptionModel.No_Subscription.name)}",
            f"{PKSubscriptionModel.One_Reg_Scan_Alerts_1_Day.value}": f"{str(PKSubscriptionModel.One_Reg_Scan_Alerts_1_Day.name)}",
            f"{PKSubscriptionModel.One_Piped_Scan_Alerts_1_Day.value}": f"{str(PKSubscriptionModel.One_Piped_Scan_Alerts_1_Day.name)}",
            f"{PKSubscriptionModel.All_Scans_1_Day.value}": f"{str(PKSubscriptionModel.All_Scans_1_Day.name)}",
            f"{PKSubscriptionModel.All_Scans_1_Week.value}": f"{str(PKSubscriptionModel.All_Scans_1_Week.name)}",
            f"{PKSubscriptionModel.All_Scans_1_Month.value}": f"{str(PKSubscriptionModel.All_Scans_1_Month.name)}",
            f"{PKSubscriptionModel.All_Scans_6_Months.value}": f"{str(PKSubscriptionModel.All_Scans_6_Months.name)}",
            f"{PKSubscriptionModel.All_Scans_1_Year.value}": f"{str(PKSubscriptionModel.All_Scans_1_Year.name)}",
        }
