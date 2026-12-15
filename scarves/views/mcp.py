"""The MCP endpoint and the page its requests land on. See `scarves/mcp.py`."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .. import mcp
from ..models import ChangeRequest, ConnectorKey
from ..sitemap import page_meta


def _key_from(request):
    header = request.headers.get("Authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return header.strip()


@csrf_exempt
def mcp_endpoint(request):
    """Answer a Claude connector. Not a page, so no `@page_meta`.

    **The key is a person's.** It is looked up by hash in `ConnectorKey`, so
    nothing in the environment can leak it and no key on file means nobody
    gets in. An account that is deactivated, or loses the `use_connector`
    permission, loses its connector at the next request.
    """
    user = ConnectorKey.owner_of(_key_from(request))
    if user is None:
        response = HttpResponse("A valid key is required.", status=401, content_type="text/plain")
        response["WWW-Authenticate"] = "Bearer"
        return response
    if request.method != "POST":
        # No server-initiated stream is offered, which the protocol spells 405.
        response = HttpResponse(status=405)
        response["Allow"] = "POST"
        return response
    payload, status = mcp.handle_body(request.body, user)
    if payload is None:
        return HttpResponse(status=status)
    return JsonResponse(payload, status=status, safe=False)


# --- the requests a connector leaves behind --------------------------------



@page_meta(
    title="Change Requests",
    description=(
        "What a Claude connector asked to have changed. It can read the data "
        "and cannot write it, so a change arrives here as a sentence for a "
        "person to do by hand, or not, and say which."
    ),
    category="Overview",
)
@login_required
def change_requests(request):
    waiting = (
        ChangeRequest.objects.filter(status=ChangeRequest.PENDING)
        .select_related("requested_by").order_by("created_at")
    )
    answered = (
        ChangeRequest.objects.exclude(status=ChangeRequest.PENDING)
        .select_related("resolved_by", "requested_by").order_by("-resolved_at")[:100]
    )
    return render(request, "scarves/change_requests.html", {"waiting": waiting, "answered": answered, "answer_max": ChangeRequest.ANSWER_MAX})


@require_POST
@login_required
def change_request_answer(request, pk):
    """Record what a person did about a request. Applies nothing itself."""
    change = get_object_or_404(ChangeRequest, pk=pk)
    verdict = request.POST.get("verdict")
    if verdict == "reopen":
        change.status = ChangeRequest.PENDING
        change.resolved_at = None
        change.resolved_by = None
    elif verdict in (ChangeRequest.DONE, ChangeRequest.REJECTED):
        change.status = verdict
        change.resolved_at = timezone.now()
        change.resolved_by = request.user
        change.answer = (request.POST.get("answer") or "").strip()[:ChangeRequest.ANSWER_MAX]
    else:
        messages.error(request, "That wasn't an answer this page knows.")
        return redirect("change_requests")
    change.save()
    return redirect("change_requests")


@page_meta(
    title="Claude Connector",
    description=(
        "Connect your own Claude to the shop's data, read-only. Shows the "
        "address to paste in, and makes or replaces your personal key."
    ),
    category="Overview",
)
@login_required
def connector_key(request):
    """Show how to connect, and make or rotate the signed-in person's key.

    The new key is printed in the answer to the click that made it and
    nowhere after — a reload shows only its last four characters. Hence no
    redirect after the POST: there would be nowhere to carry the key to.
   
    An account without the `use_connector` permission gets the page and an
    explanation instead of a button, rather than a bare refusal: the page is
    on the site map for everybody, and a 403 there reads as something broken.
    """
    allowed = ConnectorKey.allowed(request.user)
    new_key = None
    if request.method == "POST":
        if not allowed:
            return HttpResponse(status=403)
        new_key = ConnectorKey.issue(request.user)
    row = ConnectorKey.objects.filter(user=request.user).first() if allowed else None
    return render(request, "scarves/connector_key.html", {
        "allowed": allowed,
        "row": row,
        "new_key": new_key,
        "endpoint": request.build_absolute_uri(reverse("mcp_endpoint")),
    })
