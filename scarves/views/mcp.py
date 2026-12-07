"""The MCP endpoint and the page its requests land on. See `scarves/mcp.py`."""
import hmac

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .. import mcp
from ..models import ChangeRequest
from ..sitemap import page_meta


def _key_from(request):
    header = request.headers.get("Authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return header.strip()


@csrf_exempt
def mcp_endpoint(request):
    """Answer a Claude connector. Not a page, so no `@page_meta`.

    **Unset key means closed, not open.** `MCP_ACCESS_KEY` missing from the
    environment answers 404 to everything, the same as a route that does not
    exist — a deploy that lost the variable must not become a public SQL
    prompt. The comparison is constant-time for the usual reason.
    """
    expected = getattr(settings, "MCP_ACCESS_KEY", "")
    if not expected:
        return HttpResponse(status=404)
    if not hmac.compare_digest(_key_from(request).encode(), expected.encode()):
        response = HttpResponse("A valid key is required.", status=401, content_type="text/plain")
        response["WWW-Authenticate"] = "Bearer"
        return response
    if request.method != "POST":
        # No server-initiated stream is offered, which the protocol spells 405.
        response = HttpResponse(status=405)
        response["Allow"] = "POST"
        return response
    payload, status = mcp.handle_body(request.body)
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
    waiting = ChangeRequest.objects.filter(status=ChangeRequest.PENDING).order_by("created_at")
    answered = (
        ChangeRequest.objects.exclude(status=ChangeRequest.PENDING)
        .select_related("resolved_by").order_by("-resolved_at")[:100]
    )
    return render(request, "scarves/change_requests.html", {"waiting": waiting, "answered": answered})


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
        change.answer = (request.POST.get("answer") or "").strip()[:300]
    else:
        messages.error(request, "That wasn't an answer this page knows.")
        return redirect("change_requests")
    change.save()
    return redirect("change_requests")
