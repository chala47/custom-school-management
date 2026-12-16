from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError


ADMIN_GROUP = "openeducat_core.group_op_back_office_admin"
SYSTEM_GROUP = "base.group_system"


def _require_student_account_admin(env):
    if not env.su and not (
        env.user.has_group(ADMIN_GROUP) or env.user.has_group(SYSTEM_GROUP)
    ):
        raise AccessError(_("Only school administrators can manage student portal accounts."))


def _validate_portal_login(env, login, exclude_user=None):
    login = (login or "").strip()
    if not login:
        raise ValidationError(_("Enter a login username."))
    if len(login) > 255:
        raise ValidationError(_("The login username cannot exceed 255 characters."))
    if exclude_user:
        duplicate = env["res.users"].sudo().search([
            ("login", "=", login), ("id", "!=", exclude_user.id),
        ], limit=1)
    else:
        duplicate = env["res.users"].sudo().search(
            [("login", "=", login)], limit=1
        )
    if duplicate:
        raise ValidationError(_("That login username is already in use."))
    return login


def _validate_portal_credentials(env, login, password, confirmation, exclude_user=None):
    login = _validate_portal_login(env, login, exclude_user=exclude_user)
    if not password or not password.strip():
        raise ValidationError(_("Enter a password."))
    if len(password.strip()) < 8:
        raise ValidationError(_("Use a password with at least 8 characters."))
    if password != confirmation:
        raise ValidationError(_("The password and confirmation do not match."))
    return login, password.strip()


def _post_student_account_audit(env, student, message):
    student.with_env(env).message_post(body=message)


def _create_student_portal_user(env, student, login, password):
    if student.user_id:
        raise UserError(_("This student already has a linked user account."))
    if student.partner_id.user_ids:
        raise UserError(_(
            "This student's contact already has a user account. Ask an administrator "
            "to review the existing account before creating another one."
        ))
    portal_group = env.ref("base.group_portal")
    user = env["res.users"].sudo().create({
        "name": student.name,
        "partner_id": student.partner_id.id,
        "login": login,
        "group_ids": [(6, 0, [portal_group.id])],
        "is_student": True,
        "active": True,
    })
    # Uses Odoo's password change method, which hashes the value and never
    # writes the cleartext password to the users table or application logs.
    user._change_password(password)
    if not user.share or portal_group not in user.all_group_ids:
        raise UserError(_("Odoo did not create the account as a Portal user."))
    student.sudo().write({"user_id": user.id})
    _post_student_account_audit(
        env,
        student,
        _("A student Portal account was created by %s.") % env.user.display_name,
    )
    return user


class OpStudentPortalAccount(models.Model):
    _inherit = "op.student"

    ethionyx_portal_account_status = fields.Selection(
        [
            ("not_created", "Not Created"),
            ("active", "Active"),
            ("disabled", "Disabled"),
        ],
        string="Portal Account Status",
        compute="_compute_ethionyx_portal_account_status",
        groups=f"{ADMIN_GROUP},{SYSTEM_GROUP}",
    )

    @api.depends("user_id", "user_id.active", "user_id.group_ids")
    def _compute_ethionyx_portal_account_status(self):
        portal_group = self.env.ref("base.group_portal")
        for student in self:
            user = student.user_id
            if not user:
                student.ethionyx_portal_account_status = "not_created"
            elif user.active and portal_group in user.all_group_ids:
                student.ethionyx_portal_account_status = "active"
            else:
                student.ethionyx_portal_account_status = "disabled"

    def _ethionyx_open_portal_account_wizard(self, operation):
        self.ensure_one()
        _require_student_account_admin(self.env)
        if operation == "create" and self.user_id:
            raise UserError(_("This student already has a linked user account."))
        if operation != "create":
            self._ethionyx_get_portal_user()
        action = self.env.ref(
            "ethionyx_school_academic.action_ethionyx_student_portal_account_wizard"
        ).read()[0]
        action["context"] = {
            **self.env.context,
            "default_student_id": self.id,
            "default_operation": operation,
            "default_login_username": self.user_id.login if operation == "change_login" else False,
        }
        return action

    def _ethionyx_get_portal_user(self):
        self.ensure_one()
        user = self.user_id.sudo()
        portal_group = self.env.ref("base.group_portal")
        if (
            not user
            or user.partner_id != self.partner_id
            or not user.share
            or portal_group not in user.all_group_ids
        ):
            raise UserError(_(
                "The linked account is not an Odoo Portal user. Review it with an administrator."
            ))
        return user

    def action_ethionyx_create_portal_account(self):
        return self._ethionyx_open_portal_account_wizard("create")

    def action_ethionyx_change_portal_login(self):
        return self._ethionyx_open_portal_account_wizard("change_login")

    def action_ethionyx_reset_portal_password(self):
        return self._ethionyx_open_portal_account_wizard("reset_password")

    def action_ethionyx_disable_portal_account(self):
        _require_student_account_admin(self.env)
        for student in self:
            user = student._ethionyx_get_portal_user()
            if user.active:
                user.write({"active": False})
                student.message_post(body=_("The student Portal account was disabled by %s.") % self.env.user.display_name)
        return True

    def action_ethionyx_reactivate_portal_account(self):
        _require_student_account_admin(self.env)
        for student in self:
            user = student._ethionyx_get_portal_user()
            if not user.active:
                user.write({"active": True})
                student.message_post(body=_("The student Portal account was reactivated by %s.") % self.env.user.display_name)
        return True


class StudentPortalAccountWizard(models.TransientModel):
    _name = "ethionyx.school.student.portal.account.wizard"
    _description = "Manage Student Portal Account"
    _transient_max_hours = 0.1

    student_id = fields.Many2one("op.student", required=True, readonly=True)
    operation = fields.Selection(
        [
            ("create", "Create Portal Account"),
            ("change_login", "Change Login Username"),
            ("reset_password", "Reset Password"),
        ],
        required=True,
        readonly=True,
    )
    login_username = fields.Char(string="Login Username")
    password = fields.Char(string="Password", store=False, copy=False)
    password_confirmation = fields.Char(
        string="Confirm Password", store=False, copy=False
    )
    portal_account_status = fields.Selection(
        related="student_id.ethionyx_portal_account_status", readonly=True
    )
    processed = fields.Boolean(readonly=True, copy=False)

    @api.model_create_multi
    def create(self, vals_list):
        _require_student_account_admin(self.env)
        safe_values = []
        pending_operations = []
        for incoming in vals_list:
            vals = dict(incoming)
            password = vals.pop("password", False)
            confirmation = vals.pop("password_confirmation", False)
            operation = vals.get("operation") or self.env.context.get(
                "default_operation"
            )
            student_id = vals.get("student_id") or self.env.context.get(
                "default_student_id"
            )
            vals.update({"operation": operation, "student_id": student_id})
            student = self.env["op.student"].sudo().browse(
                student_id
            ).exists()
            if not student:
                raise ValidationError(_("Select a valid student."))
            vals["login_username"] = (vals.get("login_username") or "").strip()
            if operation == "create":
                if student.user_id:
                    raise UserError(_("This student already has a linked user account."))
                login, password = _validate_portal_credentials(
                    self.env, vals["login_username"], password, confirmation
                )
            elif operation == "change_login":
                password = False
                user = student._ethionyx_get_portal_user()
                login = _validate_portal_login(
                    self.env, vals["login_username"], exclude_user=user
                )
            elif operation == "reset_password":
                student._ethionyx_get_portal_user()
                login = False
                if not password or not password.strip() or len(password.strip()) < 8:
                    raise ValidationError(_("Use a password with at least 8 characters."))
                if password != confirmation:
                    raise ValidationError(_("The password and confirmation do not match."))
                password = password.strip()
            else:
                raise ValidationError(_("Select a valid portal account action."))
            vals["processed"] = True
            safe_values.append(vals)
            pending_operations.append((student, operation, login, password))

        records = super().create(safe_values)
        for wizard, (student, operation, login, password) in zip(records, pending_operations):
            if operation == "create":
                _create_student_portal_user(self.env, student, login, password)
            elif operation == "change_login":
                user = student._ethionyx_get_portal_user()
                user.write({"login": login})
                _post_student_account_audit(
                    self.env,
                    student,
                    _("The student Portal login was changed by %s.") % self.env.user.display_name,
                )
            elif operation == "reset_password":
                user = student._ethionyx_get_portal_user()
                user._change_password(password)
                _post_student_account_audit(
                    self.env,
                    student,
                    _("The student Portal password was reset by %s.") % self.env.user.display_name,
                )
        return records

    def action_apply(self):
        self.ensure_one()
        _require_student_account_admin(self.env)
        if not self.processed:
            raise UserError(_("Submit the account form to apply this change."))
        return {"type": "ir.actions.act_window_close"}
