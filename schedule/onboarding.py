"""Resident requests choose a password; only a verified admin approval enables it."""
from datetime import timedelta
from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.contrib.auth.password_validation import validate_password
from django.db import transaction, IntegrityError
from django.http import HttpResponse
from django.shortcuts import render, redirect
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods
from .identity import is_account_enabled
from .models import AccessRequest, ResidentAccess
from .security import client_address, retry_after, record_failure


class AccessRequestForm(forms.Form):
    email=forms.EmailField(label='E-mail cadastrado na residência',max_length=150,widget=forms.EmailInput(attrs={'autocomplete':'email','inputmode':'email'}))
    password1=forms.CharField(label='Escolha sua senha',max_length=128,widget=forms.PasswordInput(attrs={'autocomplete':'new-password'}),strip=False)
    password2=forms.CharField(label='Repita a senha',max_length=128,widget=forms.PasswordInput(attrs={'autocomplete':'new-password'}),strip=False)
    def clean(self):
        data=super().clean()
        email=data.get('email','').strip().casefold()
        data['email']=email
        if data.get('password1') and data.get('password2'):
            if data['password1']!=data['password2']:self.add_error('password2','As senhas não coincidem.')
            else:validate_password(data['password1'],get_user_model()(username=email,email=email))
        return data


def matching_account(email):
    from django.db.models import F, Q
    matches = list(get_user_model().objects.filter(Q(email__iexact=email) | Q(username__iexact=email))[:3])
    if len(matches) == 1:
        account = matches[0]
    elif len(matches) == 2:
        # An imported resident can retain their own email after moving to an individual login.
        link = ResidentAccess.objects.select_related('account').filter(
            resident__in=matches, account__in=matches, account__username__iexact=email,
        ).exclude(account_id=F('resident_id')).first()
        if not link:
            return None
        account = link.account
    else:
        return None
    if (account.is_staff or account.is_superuser or account.has_usable_password()
            or not is_account_enabled(account)):return None
    return account


@sensitive_post_parameters('password1','password2')
@require_http_methods(['GET','POST'])
def request_access(request):
    form=AccessRequestForm(request.POST if request.method=='POST' else None)
    if request.method=='POST':
        address=client_address(request)
        email=request.POST.get('email','').strip().casefold()[:150]
        keys=[(salted_hmac('access-requests',part,algorithm='sha256').hexdigest(),limit)
              for part,limit in [(address,100),(address+'|'+email,4)]]
        remaining=retry_after(keys,timezone.now())
        if remaining:
            response=HttpResponse('Muitas solicitações. Aguarde e tente novamente.',status=429)
            response['Retry-After']=str(remaining)
            return response
        record_failure(keys,timezone.now())
        if form.is_valid():
            account=matching_account(form.cleaned_data['email'])
            # Existing enabled passwords are never reset by a public request.
            # Unknown emails also receive the same generic acknowledgement.
            if account:
                try:
                    with transaction.atomic():
                        AccessRequest.objects.get_or_create(email=form.cleaned_data['email'],status='pending',defaults={
                            'account':account,'password_hash':make_password(form.cleaned_data['password1'])})
                except IntegrityError:pass
            return redirect('access_request_received')
    response=render(request,'registration/request_access.html',{'form':form})
    response['Cache-Control']='private, no-store'
    return response
